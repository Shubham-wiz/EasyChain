// Node module hooks for `easychain test --target js` with the stand-in AI.
//
// The exported flow imports initChatModel from "langchain". For a Test Set run with the
// stand-in AI, this sends that one import (from the flow's own files only) to
// standin-langchain.mjs, which hands back a chat model talking to Easy Chain's stand-in AI.
// The exported code itself is not changed.

let flowFiles = "";
let standIn = "";

export async function initialize(data) {
  flowFiles = data.flowFiles;
  standIn = data.standIn;
}

export async function resolve(specifier, context, nextResolve) {
  if (specifier === "langchain" && context.parentURL?.startsWith(flowFiles)) {
    return { url: standIn, shortCircuit: true };
  }
  return nextResolve(specifier, context);
}
