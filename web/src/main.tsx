import { render } from "solid-js/web";

import { App } from "./App";
import { CONFIG } from "./config";
import "./styles/index.css";

const root = document.getElementById("app");
if (!root) {
  throw new Error("roboomp dashboard: #app mount node missing");
}

if (CONFIG.brandName) {
  document.title = CONFIG.brandName;
}

render(() => <App />, root);
