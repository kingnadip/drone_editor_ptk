import React from "react";
import { createRoot } from "react-dom/client";
import HomeDashboard from "./HomeDashboard.jsx";
import "../shared/platform-framework.css";
import { initTheme } from "../shared/theme.js";

initTheme({ floating: false, defaultTheme: "light" });

createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <HomeDashboard />
  </React.StrictMode>,
);
