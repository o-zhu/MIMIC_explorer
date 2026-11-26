import fs from 'node:fs';
import crypto from 'node:crypto';
import {analyze} from '../dist/analysis.mjs';
const [input,output,k='4',coverage='.7',signals='hr,spo2']=process.argv.slice(2);
if(!input||!output)throw Error('Usage: node scripts/analyze.mjs INPUT.csv OUTPUT.json [k] [coverage] [signals]');
const raw=fs.readFileSync(input),r=analyze(raw.toString('utf8'),{k:Number(k),coverage:Number(coverage),signals:signals.split(',')});
r.provenance={input_sha256:crypto.createHash('sha256').update(raw).digest('hex'),runtime:process.version};
fs.writeFileSync(output,JSON.stringify(r,null,2)+'\n',{flag:'wx'});
console.log(JSON.stringify({status:r.status,input_people:r.input_people,eligible:r.eligible,adjusted_rand:r.adjusted_rand}));
