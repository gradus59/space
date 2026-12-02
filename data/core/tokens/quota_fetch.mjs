// Credentials arrive over stdin, never via command-line arguments or logs.
// Ported from the user's C:/projects/my/monitor (2026-11-06), trimmed to the Claude endpoint:
// on this machine Python's client gets HTTP 403 from api.anthropic.com while Node gets 200.
let input = '';
for await (const chunk of process.stdin) input += chunk;
try {
  const {url, token, extra} = JSON.parse(input);
  if (url !== 'https://api.anthropic.com/api/oauth/usage') throw Error('Unexpected endpoint');
  const response = await fetch(url, {
    method: 'GET', redirect: 'error', signal: AbortSignal.timeout(20000),
    headers: {...extra, Authorization: 'Bearer ' + token,
      Accept: 'application/json', 'User-Agent': (extra?.['User-Agent'] || 'space-tokens/0.1')}
  });
  if (!response.ok) console.log(JSON.stringify({status: response.status}));
  else console.log(JSON.stringify({status: 200, payload: await response.json()}));
} catch {
  console.log(JSON.stringify({status: 0}));
}
