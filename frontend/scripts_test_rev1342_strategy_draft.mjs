import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source=fs.readFileSync(new URL('./public/sources-static/sources-dashboard.js',import.meta.url),'utf8');
const helpers=source.slice(source.indexOf('const strategyDirty'),source.indexOf('async function loadStrategy()'));
const fields=new Map(); const $=id=>{if(!fields.has(id))fields.set(id,{value:'',textContent:'',type:'text'});return fields.get(id);};
const ctx=vm.createContext({$,document:{activeElement:null},assert});
vm.runInContext(helpers+`\napplyStrategyConfig({date_from:'2026-11-01',date_to:'2026-11-30'}); assert.equal($('st-date-from').value,'2026-11-01'); $('st-date-from').value='01/12/'; strategyDraftChanged('st-date-from'); applyStrategyConfig({date_from:'',date_to:'2026-11-30'});assert.equal($('st-date-from').value,'01/12/'); $('st-date-from').value='';strategyDraftChanged('st-date-from');applyStrategyConfig({date_from:'2026-11-01'});assert.equal($('st-date-from').value,'');assert.equal(strategyDate('29/02/2028'),'2028-02-29');assert.equal(strategyDate('2026-12-01'),'2026-12-01');assert.equal(strategyDate(''),'');assert.throws(()=>strategyDate('31/02/2026'));assert.throws(()=>strategyDate('01/12/'));document.activeElement=$('st-date-to');$('st-date-to').value='30/';applyStrategyConfig({date_to:''});assert.equal($('st-date-to').value,'30/');`,ctx);
console.log('PASS strategy draft, intentional clear, focus, ISO/local format and invalid calendar');
vm.runInContext(`
const reported=strategyDateRange('03/02/2025','04/06/2025');
assert.equal(reported.date_from,'2025-02-03');assert.equal(reported.date_to,'2025-06-04');assert.equal(reported.days,122);
assert.equal(strategyDateRange('01/01/2028','31/12/2028').days,366);
assert.equal(strategyDateRange('','').days,null);
assert.throws(()=>strategyDateRange('01/01/2025','02/01/2026'),/366/);
assert.throws(()=>strategyDateRange('04/06/2025','03/02/2025'),/sebelum/);
assert.throws(()=>strategyDateRange('03/02/2025',''),/kedua/);
`,ctx);
console.log('PASS reported 122-day period, 366-day limit, rolling and date order');
