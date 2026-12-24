import { execSync } from "child_process";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as apigateway from "aws-cdk-lib/aws-apigateway";
import * as agentcore from "aws-cdk-lib/aws-bedrockagentcore";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

// 回答に使うモデル。global. の推論プロファイルは空いているリージョンへ振り分けられる
const MODEL_ID = "global.anthropic.claude-sonnet-5-5";
// 1日にエージェントを呼べる回数（日本時間の0時に戻る）。友だち追加は誰でもできるので、モデルの費用に天井を置く
const DAILY_LIMIT_PER_USER = "50";
const DAILY_LIMIT_ALL = "200";
// ログは調べものに使う1か月だけ残す（既定の「無期限」だと友だちの会話の記録が残り続け、保管料もかさむ）
const LOG_RETENTION = logs.RetentionDays.ONE_MONTH;

/**
 * Python のコードと依存を、arm64 の Linux 向けに手元の uv でまとめる（Docker 不要）。
 * AgentCore Runtime と Lambda はどちらも arm64 なので、依存は arm64 Linux 用の配布物を取る。
 */
function uvBundling(dir: string): cdk.BundlingOptions {
  return {
    image: cdk.DockerImage.fromRegistry("unused"), // local が成功すれば使われない
    local: {
      tryBundle(outputDir: string) {
        execSync(
          `uv pip install -q --python-platform aarch64-manylinux2014 --python-version 3.13 ` +
            `--only-binary=:all: --target "${outputDir}" -r "${path.join(dir, "requirements.txt")}"`,
          { stdio: "inherit" },
        );
        execSync(`cp "${dir}"/*.py "${outputDir}"/`, { stdio: "inherit" });
        execSync(`find "${outputDir}" -name __pycache__ -type d -prune -exec rm -rf {} +`, { stdio: "inherit" });
        return true;
      },
    },
  };
}

export class AgentcoreLineChatbotStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // 鍵が空のままデプロイすると、本番の Lambda の鍵が空で上書きされて応答できなくなる
    for (const key of ["LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN"]) {
      if (!process.env[key]) throw new Error(`${key} が空です。.env.local を用意してください`);
    }

    // ========================================
    // AgentCore Runtime
    // ========================================
    // エージェントのフォルダの中身から作る印。Lambda が会話IDに混ぜ、デプロイのたびに新しい実行環境へ切り替える
    const agentDir = path.join(__dirname, "../agent");
    const agentBuild = cdk.FileSystem.fingerprint(agentDir, { exclude: ["__pycache__"] }).slice(0, 12);

    const runtime = new agentcore.Runtime(this, "ChatbotAgentRuntime", {
      // 2026-12 にコンテナから zip へ載せ替えた。載せ方は同じ Runtime のまま変えられないため、名前を変えて作り直した
      runtimeName: "agentcore_line_chatbot_zip",
      // コンテナではなくコードの zip で載せる（ECR とイメージのビルドが要らない）
      agentRuntimeArtifact: agentcore.AgentRuntimeArtifact.fromCodeAsset({
        path: agentDir,
        runtime: agentcore.AgentCoreRuntime.PYTHON_3_13,
        entrypoint: ["opentelemetry-instrument", "agent.py"],
        bundling: uvBundling(agentDir),
      }),
      networkConfiguration:
        agentcore.RuntimeNetworkConfiguration.usingPublicNetwork(),
      environmentVariables: {
        AGENT_OBSERVABILITY_ENABLED: "true",
        OTEL_PYTHON_DISTRO: "aws_distro",
        OTEL_PYTHON_CONFIGURATOR: "aws_configurator",
        OTEL_EXPORTER_OTLP_PROTOCOL: "http/protobuf",
        // Strands の独自メトリクスは呼び出しごとの ID を次元にして増え続けるので送らない。トレースとログは残す
        OTEL_METRICS_EXPORTER: "none",
        // Strands の計測は既定で会話の入出力とツールの結果をログへ書く。空の許可リストを渡すと全部を伏せる
        OTEL_SEMCONV_STABILITY_OPT_IN: "gen_ai_unredacted_attributes=",
        // ADOT は AgentCore の観測を有効にすると、Bedrock 呼び出しの指示文・発言・回答を gen_ai のログに載せる設定を既定で true にする。
        // 上の設定では伏せられないので、明示して止める（2026-12-11 に Runtime のログで発言の本文が残るのを確認）
        OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT: "false",
        MODEL_ID,
        // Brave のキーを保管庫から読むためのワークロード ID（README の手順で作る）
        BRAVE_WORKLOAD: "agentcore-line-chatbot",
      },
    });

    // Web検索は Brave（AWS Marketplace の従量課金）。キーは AgentCore Identity の API キー保管庫 brave から読む
    const vault = `arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:token-vault/default`;
    runtime.addToRolePolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:GetResourceApiKey'],
      resources: [vault, `${vault}/apikeycredentialprovider/brave`,
        `arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:workload-identity-directory/default`,
        `arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:workload-identity-directory/default/workload-identity/*`],
    }));
    runtime.addToRolePolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:GetWorkloadAccessToken'],
      resources: [`arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:workload-identity-directory/default`,
        `arn:${this.partition}:bedrock-agentcore:${this.region}:${this.account}:workload-identity-directory/default/workload-identity/agentcore-line-chatbot`],
    }));
    runtime.addToRolePolicy(new iam.PolicyStatement({
      actions: ['secretsmanager:GetSecretValue'],
      resources: [`arn:${this.partition}:secretsmanager:${this.region}:${this.account}:secret:bedrock-agentcore-identity!default/apikey/brave-*`],
    }));

    // Bedrock モデル呼び出し権限（MODEL_ID のモデルだけ）
    const foundationModel = MODEL_ID.replace(/^global\./, "");
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "bedrock:InvokeModel",
          "bedrock:InvokeModelWithResponseStream",
        ],
        resources: [
          `arn:${this.partition}:bedrock:*::foundation-model/${foundationModel}`,
          `arn:${this.partition}:bedrock:*:${this.account}:inference-profile/${MODEL_ID}`,
        ],
      })
    );

    // ========================================
    // Lambda (Webhook Handler + SSE Bridge)
    // ========================================
    // 1日の回数を数える表。行は3日で消える
    const usageTable = new dynamodb.Table(this, "UsageTable", {
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "expires",
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const webhookFn = new lambda.Function(this, "WebhookFunction", {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: "webhook.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda"), {
        bundling: uvBundling(path.join(__dirname, "../lambda")),
      }),
      timeout: cdk.Duration.seconds(120),
      memorySize: 256,
      // 署名の無い要求を大量に送られても、同時に動く数をここで止める
      reservedConcurrentExecutions: 10,
      environment: {
        USAGE_TABLE: usageTable.tableName,
        DAILY_LIMIT_PER_USER,
        DAILY_LIMIT_ALL,
        LINE_CHANNEL_SECRET: process.env.LINE_CHANNEL_SECRET!,
        LINE_CHANNEL_ACCESS_TOKEN: process.env.LINE_CHANNEL_ACCESS_TOKEN!,
        AGENTCORE_RUNTIME_ARN: runtime.agentRuntimeArn,
        // 障害対応中の案内文。入れるとエージェントを呼ばずにこの文面だけを返す
        MAINTENANCE_MESSAGE: process.env.MAINTENANCE_MESSAGE || "",
        AGENT_BUILD: agentBuild,
      },
    });

    // Lambda → AgentCore 呼び出し権限
    runtime.grantInvokeRuntime(webhookFn);
    usageTable.grant(webhookFn, "dynamodb:UpdateItem");

    // どちらのロググループもサービスが自動で作るので、保持期間だけを後から設定する（既にあっても上書きできる）
    new logs.LogRetention(this, "WebhookLogRetention", {
      logGroupName: `/aws/lambda/${webhookFn.functionName}`,
      retention: LOG_RETENTION,
    });
    new logs.LogRetention(this, "RuntimeLogRetention", {
      logGroupName: `/aws/bedrock-agentcore/runtimes/${runtime.agentRuntimeId}-DEFAULT`,
      retention: LOG_RETENTION,
    });

    // ========================================
    // API Gateway (REST API - 非同期 Lambda 呼び出し)
    // ========================================
    const api = new apigateway.RestApi(this, "WebhookApi", {
      restApiName: "agentcore-line-chatbot-webhook",
      description: "LINE Webhook endpoint for AgentCore LINE Chatbot",
      deployOptions: { throttlingRateLimit: 20, throttlingBurstLimit: 40 },
    });

    // API Gateway → Lambda 非同期呼び出し用ロール
    const apiGatewayRole = new iam.Role(this, "ApiGatewayLambdaRole", {
      assumedBy: new iam.ServicePrincipal("apigateway.amazonaws.com"),
    });
    webhookFn.grantInvoke(apiGatewayRole);

    // Lambda 非同期呼び出し統合
    const lambdaIntegration = new apigateway.AwsIntegration({
      service: "lambda",
      path: `2015-03-31/functions/${webhookFn.functionArn}/invocations`,
      integrationHttpMethod: "POST",
      options: {
        credentialsRole: apiGatewayRole,
        requestParameters: {
          "integration.request.header.X-Amz-Invocation-Type": "'Event'",
        },
        requestTemplates: {
          "application/json": `{
  "body": "$util.escapeJavaScript($input.body)",
  "signature": "$input.params('x-line-signature')"
}`,
        },
        integrationResponses: [
          {
            statusCode: "200",
            responseTemplates: {
              "application/json": '{"message": "accepted"}',
            },
          },
        ],
      },
    });

    const webhook = api.root.addResource("webhook");
    webhook.addMethod("POST", lambdaIntegration, {
      methodResponses: [{ statusCode: "200" }],
    });

    // ========================================
    // Outputs
    // ========================================
    new cdk.CfnOutput(this, "WebhookUrl", {
      value: `${api.url}webhook`,
      description: "LINE Webhook URL",
    });

    new cdk.CfnOutput(this, "AgentRuntimeArn", {
      value: runtime.agentRuntimeArn,
      description: "AgentCore Runtime ARN",
    });
  }
}
