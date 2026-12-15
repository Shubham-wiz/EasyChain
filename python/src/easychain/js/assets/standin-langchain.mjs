// LangChain.js for a flow run with the stand-in AI (see hooks.mjs): everything as it is,
// except initChatModel, which gives every step a chat model that talks to Easy Chain's
// stand-in AI (its fake OpenAI server, model "stand-in"), whatever provider the step names.

import { ChatOpenAI } from "@langchain/openai";

export * from "langchain";

export async function initChatModel(_model, _options) {
  return new ChatOpenAI({
    model: "stand-in",
    apiKey: "sk-stand-in",
    configuration: { baseURL: process.env.EASYCHAIN_STAND_IN_URL },
  });
}
