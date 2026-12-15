import React from "react";
import { createRoot } from "react-dom/client";
import App from "./App.jsx";
// Load route-specific UI CSS before the canonical platform framework.
// Intelligence is lazy-loaded at the component level, but its styles must not
// arrive later and override the shared framework after navigation.
import "./pages/intelligence.css";
import "./styles/app.css";
import "../shared/platform-framework.css";
import { initTheme } from "../shared/theme.js";

initTheme({ floating: false, defaultTheme: "light" });

createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
