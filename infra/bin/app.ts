import * as cdk from 'aws-cdk-lib';
import { AssistantStack } from '../lib/assistant-stack.js';

// デプロイ先は、いま使っている AWS の認証情報のアカウントと、CDK_DEFAULT_REGION（なければ東京リージョン）
const env = {
  account: process.env.CDK_DEFAULT_ACCOUNT,
  region: process.env.CDK_DEFAULT_REGION ?? 'ap-northeast-1',
};
const app = new cdk.App();
cdk.Tags.of(app).add('Project', 'agentcore-line-chatbot');

new AssistantStack(app, 'AgentCoreLineChatbot', { env });
