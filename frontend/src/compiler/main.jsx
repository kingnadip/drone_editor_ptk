import React from "react";
import { createRoot } from "react-dom/client";
import { initTheme } from "../shared/theme.js";
import App from "./App.jsx";
import CompilerErrorBoundary from "./CompilerErrorBoundary.jsx";
import "./styles/compiler.css";
import "../shared/platform-framework.css";
import "./styles/compiler-workbench.css";

initTheme({ floating: false, defaultTheme: "light" });
createRoot(document.getElementById("root")).render(<React.StrictMode><CompilerErrorBoundary><App /></CompilerErrorBoundary></React.StrictMode>);
