import * as path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as cdk from 'aws-cdk-lib';
import * as bedrock from 'aws-cdk-lib/aws-bedrock';
import * as agentcore from 'aws-cdk-lib/aws-bedrockagentcore';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as s3assets from 'aws-cdk-lib/aws-s3-assets';
import type { Construct } from 'constructs';

const currentDir = path.dirname(fileURLToPath(import.meta.url));
const root = path.join(currentDir, '../..');
const NAME = 'agentcore-line-chatbot';
// LINE のトークンやグループIDなどの設定の置き場（値は CDK の外で入れる。infra/scripts/put_param.py）
const PARAM_PREFIX = `/${NAME}`;
// デプロイ時に環境変数で変えられる設定（.env.example）
const env = (key: string, fallback = '') => process.env[key] ?? fallback;
const OWNER_NAME = env('OWNER_NAME', 'オーナー');
const MODEL_ID = env('MODEL_ID', 'global.anthropic.claude-sonnet-5-5');
const MODEL_API = env('MODEL_API', 'claude-sonnet-5-5');
// SES で送信元にする検証済みの ID（ドメインかメールアドレス）。空なら notify_owner の送信を許可しない
const NOTIFY_SES_IDENTITY = env('NOTIFY_SES_IDENTITY');

export class AssistantStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: cdk.StackProps) {
    super(scope, id, props);

    const paramArn = `arn:${this.partition}:ssm:${this.region}:${this.account}:parameter${PARAM_PREFIX}`;
    const readParams = new iam.PolicyStatement({
      actions: ['ssm:GetParametersByPath', 'ssm:GetParameter'],
      resources: [paramArn, `${paramArn}/*`],
    });

    // グループの会話の控え。7日で消える（ttl は書き込み側が入れる）
    const chat = new dynamodb.Table(this, 'Chat', {
      tableName: `${NAME}-chat`,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'ttl',
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // ── エージェント（Strands）。コンテナを作らず、コードの zip を直接載せる ──
    // zip は infra/scripts/build-agent.sh が作る（npm run build:agent）
    const agentCode = new s3assets.Asset(this, 'AgentCode', { path: path.join(root, 'build/agent.zip') });
    const runtimeRole = new iam.Role(this, 'RuntimeRole', {
      roleName: `${NAME}-runtime`,
      assumedBy: new iam.ServicePrincipal('bedrock-agentcore.amazonaws.com'),
    });
    agentCode.grantRead(runtimeRole);
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'],
      resources: [
        `arn:${this.partition}:bedrock:*::foundation-model/*`,
        `arn:${this.partition}:bedrock:*:${this.account}:inference-profile/*`,
      ],
    }));
    // Web検索は Brave（AWS Marketplace の従量課金）。キーは AgentCore Identity の API キー保管庫 brave から読む
    const vault = `arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:token-vault/default`;
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:GetResourceApiKey'],
      resources: [vault, `${vault}/apikeycredentialprovider/brave`,
        `arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:workload-identity-directory/default`,
        `arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:workload-identity-directory/default/workload-identity/*`],
    }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['secretsmanager:GetSecretValue'],
      resources: [`arn:${this.partition}:secretsmanager:${this.region}:${this.account}:secret:bedrock-agentcore-identity!default/apikey/brave-*`],
    }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({ actions: ['logs:DescribeLogGroups'], resources: ['*'] }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['logs:CreateLogGroup', 'logs:CreateLogStream', 'logs:PutLogEvents'],
      resources: [
        `arn:${this.partition}:logs:${this.region}:${this.account}:log-group:/aws/bedrock-agentcore/runtimes/*`,
        `arn:${this.partition}:logs:${this.region}:${this.account}:log-group:/aws/bedrock-agentcore/runtimes/*:*`,
      ],
    }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['xray:PutTelemetryRecords', 'xray:PutTraceSegments', 'cloudwatch:PutMetricData'],
      resources: ['*'],
    }));
    runtimeRole.addToPolicy(readParams);
    // 会話の控えを読む。メモ（pk="memo"）と機能の要望（pk="wish"）はエージェントが書く
    chat.grantReadWriteData(runtimeRole);

    // ── 記憶（AgentCore Memory）。グループの発言はすべて短期記憶（イベント）へ積み、7日で消える。
    // Memory がそこから好みと事実を抜き出して長期記憶へ移す ──
    const memory = new agentcore.CfnMemory(this, 'Memory', {
      name: 'agentcore_line_chatbot_memory',
      description: 'LINE の家族グループの会話（7日）と、そこから抜き出した好み・家族の事実',
      eventExpiryDuration: 7,
      memoryStrategies: [
        // 好みは人ごと（actorId は LINE のユーザーID）、事実は家族みんなで1つの棚
        { userPreferenceMemoryStrategy: { name: 'preferences', namespaces: ['/people/{actorId}/preferences'] } },
        { semanticMemoryStrategy: { name: 'facts', namespaces: ['/family/facts'] } },
      ],
    });
    // ── 会話のあらすじ用の Memory。発言を「家族」という1つの流れでも積み、
    // 1日ごとのあらすじを作らせる。あらすじは90日で消える。上の Memory と分けているのは、
    // 方式がその Memory の全部の発言に働くため（混ぜると、人ごとの流れにもあらすじ、家族の流れにも好みができる）──
    const talks = new agentcore.CfnMemory(this, 'TalksMemory', {
      name: 'agentcore_line_chatbot_talks',
      description: 'LINE の家族グループの会話（7日）と、1日ごとのあらすじ（90日）',
      eventExpiryDuration: 7,
      memoryStrategies: [
        { summaryMemoryStrategy: { name: 'daily', namespaces: ['/talks/{actorId}/{sessionId}/'] } },
      ],
    });
    // あらすじの期限（90日）は、aws-cdk-lib 2.274.0 の型にも同梱の検査にもまだ無い項目なので、
    // デプロイのあとに infra/scripts/talks_ttl.py で設定する（Memory を作り直したら打ち直す）
    const writeMemory = new iam.PolicyStatement({
      actions: ['bedrock-agentcore:CreateEvent'],
      resources: [memory.attrMemoryArn, talks.attrMemoryArn],
    });
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:RetrieveMemoryRecords', 'bedrock-agentcore:DeleteMemoryRecord'],
      resources: [memory.attrMemoryArn, talks.attrMemoryArn],
    }));

    // ── 家族ノート（Bedrock のマネージド型ナレッジベース）。元の文書は手元の Markdown のフォルダ。
    // 置き場への書き出しと取り込みは infra/scripts/knowledge.py で行う ──
    const knowledge = new s3.Bucket(this, 'Knowledge', {
      bucketName: `${NAME}-knowledge-${this.account}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const kbRole = new iam.Role(this, 'KbRole', {
      roleName: `${NAME}-kb`,
      assumedBy: new iam.ServicePrincipal('bedrock.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': this.account },
          ArnLike: { 'aws:SourceArn': `arn:${this.partition}:bedrock:${this.region}:${this.account}:knowledge-base/*` },
        },
      }),
    });
    kbRole.addToPolicy(new iam.PolicyStatement({ actions: ['s3:ListBucket'], resources: [knowledge.bucketArn] }));
    kbRole.addToPolicy(new iam.PolicyStatement({ actions: ['s3:GetObject'], resources: [knowledge.arnForObjects('kb/*')] }));
    kbRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock:ListFoundationModels', 'bedrock:ListCustomModels'], resources: ['*'],
    }));
    const knowledgeBase = new bedrock.CfnKnowledgeBase(this, 'Kb', {
      name: `${NAME}-kb`,
      description: '家族ノート（呼び名・好み・家の決まり・よく行く店・出来事の年表）',
      roleArn: kbRole.roleArn,
      knowledgeBaseConfiguration: {
        type: 'MANAGED',
        managedKnowledgeBaseConfiguration: { embeddingModelType: 'MANAGED' },
      },
    });
    knowledgeBase.node.addDependency(kbRole);
    new bedrock.CfnDataSource(this, 'KbSource', {
      knowledgeBaseId: knowledgeBase.attrKnowledgeBaseId,
      name: `${NAME}-kb-s3`,
      dataSourceConfiguration: {
        type: 'MANAGED_KNOWLEDGE_BASE_CONNECTOR',
        managedKnowledgeBaseConnectorConfiguration: {
          connectorParameters: {
            type: 'S3',
            version: '1',
            connectionConfiguration: { bucketName: knowledge.bucketName, bucketOwnerAccountId: this.account },
            filterConfiguration: { inclusionPrefixes: ['kb/'] },
          },
        },
      },
    });
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock:Retrieve'],
      resources: [knowledgeBase.attrKnowledgeBaseArn],
    }));

    // リマインド。エージェントが時刻の予約を作り、時刻になったら Scheduler が投稿係を呼ぶ
    const posterArn = `arn:${this.partition}:lambda:${this.region}:${this.account}:function:${NAME}-poster`;
    const reminders = new scheduler.CfnScheduleGroup(this, 'Reminders', { name: NAME });
    const schedulerRole = new iam.Role(this, 'SchedulerRole', {
      roleName: `${NAME}-scheduler`,
      assumedBy: new iam.ServicePrincipal('scheduler.amazonaws.com'),
    });
    schedulerRole.addToPolicy(new iam.PolicyStatement({ actions: ['lambda:InvokeFunction'], resources: [posterArn] }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['scheduler:CreateSchedule', 'scheduler:GetSchedule', 'scheduler:DeleteSchedule'],
      resources: [`arn:${this.partition}:scheduler:${this.region}:${this.account}:schedule/${NAME}/*`],
    }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({ actions: ['scheduler:ListSchedules'], resources: ['*'] }));

    // オーナーへの連絡の仲介（SES でメールを送る）。送信元の ID の検証は CDK の外で済ませておく
    if (NOTIFY_SES_IDENTITY) {
      runtimeRole.addToPolicy(new iam.PolicyStatement({
        actions: ['ses:SendEmail'],
        resources: [`arn:${this.partition}:ses:${this.region}:${this.account}:identity/${NOTIFY_SES_IDENTITY}`],
      }));
    }
    // ページを開いて読む道具（AgentCore の既定のブラウザ）
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:StartBrowserSession', 'bedrock-agentcore:GetBrowserSession',
        'bedrock-agentcore:StopBrowserSession', 'bedrock-agentcore:ConnectBrowserAutomationStream'],
      resources: [`arn:${this.partition}:bedrock-agentcore:${this.region}:aws:browser/*`],
    }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['iam:PassRole'],
      resources: [schedulerRole.roleArn],
      conditions: { StringEquals: { 'iam:PassedToService': 'scheduler.amazonaws.com' } },
    }));

    // 回答は Claude API を先に使う（agent/fallback.py。使えなければ Bedrock）。Claude API へは ID 連携で入り、
    // 実行ロールの身元を示す証明書を STS からもらう。アカウントの Outbound web identity federation は有効にしてある
    runtimeRole.addToPolicy(new iam.PolicyStatement({ actions: ['sts:GetWebIdentityToken'], resources: ['*'] }));

    // オーナーの Google（メールの読み取りと予定の読み書き）の鍵は AgentCore Identity の保管庫から受け取る（agent/google_identity.py）。
    // 身元（ワークロード ID）と鍵の発行元（資格情報プロバイダー）は infra/scripts/google_identity.py setup が作る
    // （発行元は Google の client secret を持つので、テンプレートへ書かない）。どの発行元を使えるかは、この実行ロールの許可だけで決まる
    const GOOGLE_WORKLOAD = NAME;
    const GOOGLE_PROVIDER = `${NAME}-google`;
    const identityArn = (suffix: string) => `arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:${suffix}`;
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:GetWorkloadAccessTokenForUserId', 'bedrock-agentcore:GetWorkloadAccessToken'],
      resources: [
        identityArn('workload-identity-directory/default'),
        identityArn(`workload-identity-directory/default/workload-identity/${GOOGLE_WORKLOAD}`),
      ],
    }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:GetResourceOauth2Token'],
      resources: [
        identityArn('workload-identity-directory/default'),
        identityArn(`workload-identity-directory/default/workload-identity/${GOOGLE_WORKLOAD}`),
        identityArn('token-vault/default'),
        identityArn(`token-vault/default/oauth2credentialprovider/${GOOGLE_PROVIDER}`),
      ],
    }));
    runtimeRole.addToPolicy(new iam.PolicyStatement({
      actions: ['secretsmanager:GetSecretValue'],
      resources: [`arn:${this.partition}:secretsmanager:${this.region}:${this.account}:secret:bedrock-agentcore-identity!default/oauth2/${GOOGLE_PROVIDER}-*`],
    }));

    const runtime = new agentcore.CfnRuntime(this, 'Runtime', {
      agentRuntimeName: 'agentcore_line_chatbot',
      description: 'LINE の家族グループで動くアシスタント',
      agentRuntimeArtifact: {
        codeConfiguration: {
          code: { s3: { bucket: agentCode.s3BucketName, prefix: agentCode.s3ObjectKey } },
          runtime: 'PYTHON_3_13',
          entryPoint: ['opentelemetry-instrument', 'main.py'],
        },
      },
      networkConfiguration: { networkMode: 'PUBLIC' },
      protocolConfiguration: 'HTTP',
      roleArn: runtimeRole.roleArn,
      environmentVariables: {
        AGENT_OBSERVABILITY_ENABLED: 'true',
        OTEL_PYTHON_DISTRO: 'aws_distro',
        OTEL_PYTHON_CONFIGURATOR: 'aws_configurator',
        OTEL_EXPORTER_OTLP_PROTOCOL: 'http/protobuf',
        // Strands の計測は回ごとのIDを次元にして独自メトリクスが増え続けるので送らない。トレースとログは残す。
        // 会話の本文はトレースとログへ残さない（下の OTEL_SEMCONV_STABILITY_OPT_IN で伏せる。家族の会話を控え以外に置かない）
        OTEL_METRICS_EXPORTER: 'none',
        // Strands の計測は既定で会話の入出力と道具の結果（荷物の品名など）をログへ書く。空の許可リストを渡すと全部を伏せる
        // （strands/telemetry/tracer.py の gen_ai_unredacted_attributes。2026-11-18 にログから品名が消えることを実測）
        OTEL_SEMCONV_STABILITY_OPT_IN: 'gen_ai_unredacted_attributes=',
        OWNER_NAME,
        MODEL_ID,
        // on のとき（下の ID 連携があれば）回答は Claude API を先に使い、使えなければ Bedrock へ切り替える。off なら Bedrock だけ
        ANTHROPIC_PRIMARY: env('ANTHROPIC_PRIMARY', 'on'),
        MODEL_API,
        // Claude Console の Workload identity で作る ID 連携（README）。秘密の値ではない。ルール ID が空なら Bedrock だけで答える
        CLAUDE_WIF_RULE_ID: env('CLAUDE_WIF_RULE_ID'),
        CLAUDE_WIF_ORGANIZATION_ID: env('CLAUDE_WIF_ORGANIZATION_ID'),
        CLAUDE_WIF_SERVICE_ACCOUNT_ID: env('CLAUDE_WIF_SERVICE_ACCOUNT_ID'),
        CHAT_TABLE: chat.tableName,
        MEMORY_ID: memory.attrMemoryId,
        TALKS_MEMORY_ID: talks.attrMemoryId,
        KNOWLEDGE_BASE_ID: knowledgeBase.attrKnowledgeBaseId,
        PARAM_PREFIX,
        SCHEDULER_GROUP: reminders.name!,
        SCHEDULER_ROLE_ARN: schedulerRole.roleArn,
        POSTER_ARN: posterArn,
        GOOGLE_WORKLOAD,
        BRAVE_WORKLOAD: GOOGLE_WORKLOAD,
        GOOGLE_PROVIDER,
        GOOGLE_USER: env('GOOGLE_USER', 'owner'),
        GOOGLE_LOGIN_HINT: env('GOOGLE_LOGIN_HINT'),
      },
    });
    runtime.node.addDependency(runtimeRole);

    // ── Lambda（受付・考える係・投稿係）。外部ライブラリなし ──
    const code = lambda.Code.fromAsset(path.join(root, 'functions'), { exclude: ['**/__pycache__', '**/*.pyc'] });
    const fn = (idName: string, handler: string, timeout: number, environment: Record<string, string>) =>
      new lambda.Function(this, idName, {
        functionName: `${NAME}-${handler}`,
        runtime: lambda.Runtime.PYTHON_3_13,
        architecture: lambda.Architecture.ARM_64,
        handler: `${handler}.handler`,
        code,
        timeout: cdk.Duration.seconds(timeout),
        memorySize: 256,
        logGroup: new logs.LogGroup(this, `${idName}Logs`, {
          logGroupName: `/aws/lambda/${NAME}-${handler}`,
          retention: logs.RetentionDays.ONE_MONTH,
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        }),
        environment: { CHAT_TABLE: chat.tableName, PARAM_PREFIX, ...environment },
      });

    // AGENT_BUILD：エージェントを載せ替えたら会話IDを変える。同じ会話IDは古い実行環境へ届き続け、新しいコードが使われないため
    const worker = fn('Worker', 'worker', 300, {
      RUNTIME_ARN: runtime.attrAgentRuntimeArn,
      AGENT_BUILD: agentCode.assetHash.slice(0, 12),
    });
    worker.addToRolePolicy(readParams);
    worker.addToRolePolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:InvokeAgentRuntime'],
      resources: [runtime.attrAgentRuntimeArn, `${runtime.attrAgentRuntimeArn}/*`],
    }));
    worker.addEnvironment('MEMORY_ID', memory.attrMemoryId);
    worker.addEnvironment('TALKS_MEMORY_ID', talks.attrMemoryId);
    worker.addToRolePolicy(writeMemory);
    chat.grantReadWriteData(worker);  // 直前の画像のIDを探す・メンションに添えた画像のIDを書き足す

    const receiver = fn('Receiver', 'receiver', 15, { WORKER_FUNCTION: worker.functionName });
    receiver.addToRolePolicy(readParams);
    receiver.addEnvironment('MEMORY_ID', memory.attrMemoryId);
    receiver.addEnvironment('TALKS_MEMORY_ID', talks.attrMemoryId);
    receiver.addToRolePolicy(writeMemory);
    worker.grantInvoke(receiver);
    chat.grantWriteData(receiver);
    // LINE の Webhook の宛先。認証は LINE の署名（receiver が確かめる）
    const url = receiver.addFunctionUrl({ authType: lambda.FunctionUrlAuthType.NONE });

    const poster = fn('Poster', 'poster', 30, {});
    poster.addToRolePolicy(readParams);
    chat.grantWriteData(poster);

    // 機能の要望を手元から見る・片付ける窓口（line-wishes コマンド用）
    const wishes = fn('Wishes', 'wishes', 15, {});
    chat.grantReadWriteData(wishes);

    // Claude Code から家族へ質問し、返事を読む窓口（line-ask コマンド用）。読めるのは質問のあと72時間の家族の発言だけ
    const asks = fn('Asks', 'asks', 30, {});
    asks.addToRolePolicy(readParams);
    chat.grantReadWriteData(asks);

    // 手元の line-say / line-ask / line-wishes コマンド用。できるのは3つの窓口を呼ぶことだけ（LINE のトークンは手元に置かない）
    const cliUser = new iam.User(this, 'CliUser', { userName: `${NAME}-cli` });
    poster.grantInvoke(cliUser);
    wishes.grantInvoke(cliUser);
    asks.grantInvoke(cliUser);

    new cdk.CfnOutput(this, 'WebhookUrl', { value: url.url });
    new cdk.CfnOutput(this, 'RuntimeArn', { value: runtime.attrAgentRuntimeArn });
    new cdk.CfnOutput(this, 'PosterFunction', { value: poster.functionName });
    new cdk.CfnOutput(this, 'MemoryId', { value: memory.attrMemoryId });
    new cdk.CfnOutput(this, 'TalksMemoryId', { value: talks.attrMemoryId });
    new cdk.CfnOutput(this, 'KnowledgeBaseId', { value: knowledgeBase.attrKnowledgeBaseId });
    new cdk.CfnOutput(this, 'KnowledgeBucket', { value: knowledge.bucketName });
  }
}
