import { render } from "solid-js/web";
import { INJECTED } from "./api/config";
import { App } from "./app/App";
import "./ui/styles.css";

const root = document.getElementById("app");
if (!root) throw new Error("roboomp console: #app mount node missing");

document.title = INJECTED.brandName;
render(() => <App />, root);
