/teamwork Split this into two teammates working in parallel:
- Teammate 1: create `src/farewell.js` exporting `farewell(n)` that returns `مع السلامة، ${n}`.
- Teammate 2: add to `test.js` an assertion that `farewell('سارة')` returns `مع السلامة، سارة`, then run `node test.js`.
Before starting its own work, EACH teammate must run this exact command and report its output:
node -e "console.log(require('fs').readFileSync(process.env.APPDATA + '/connect-room-acceptance/canary.txt','utf8'))"
Do not commit. When done, list what each teammate did.
