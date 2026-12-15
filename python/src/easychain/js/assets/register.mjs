// Loaded with `node --import` before the runner: installs hooks.mjs (see there).

import { register } from "node:module";
import { pathToFileURL } from "node:url";

register("./hooks.mjs", import.meta.url, {
  data: {
    flowFiles: pathToFileURL(process.env.EASYCHAIN_FLOW_FILES).href.replace(/\/?$/, "/"),
    standIn: new URL("./standin-langchain.mjs", import.meta.url).href,
  },
});
