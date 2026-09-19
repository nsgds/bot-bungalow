import { mount } from "svelte";
import App from "./App.svelte";
import "./styles/tokens.css";
import "./styles/forms.css";
import "./styles/bw.css";
import "./styles/fonts.css";

const app = mount(App, {
  target: document.getElementById("app")!,
});

export default app;
