import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import "./style.css";
import "../shared/platform-framework.css";
import { initTheme } from "../shared/theme.js";

initTheme({ floating: false, defaultTheme: "light" });

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
