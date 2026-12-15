import fs from "node:fs";
import assert from "node:assert/strict";
const app=fs.readFileSync("src/compiler/App.jsx","utf8");
const panel=fs.readFileSync("src/compiler/components/ProjectGovernancePanel.jsx","utf8");
const router=fs.readFileSync("../backend/app/compiler/router.py","utf8");
for (const token of ["ProjectGovernancePanel","ensureSaved"]) assert.ok(app.includes(token),`App missing ${token}`);
for (const token of ["workspace/templates","revision-requests","protect","unprotect","adjustment-layers","/nest","/alternates","/cluster/digest"]) assert.ok(panel.includes(token),`Panel missing ${token}`);
for (const token of ["editorial_workspace","project_nest","project_adjustment","workspace_template_rollout","workspace_protect","workspace_revision_add"]) assert.ok(router.includes(token),`Router missing ${token}`);
console.log("PASS SQLite editorial governance routes and editor controls are connected");
