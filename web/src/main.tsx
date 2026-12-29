import "@stencil-hq/ui/styles.css";
import { render } from "solid-js/web";
import { INJECTED } from "./api/config";
import { App } from "./app/App";

const root = document.getElementById("app");
if (!root) throw new Error("roboomp console: #app mount node missing");

document.title = INJECTED.brandName;
render(() => <App />, root);
