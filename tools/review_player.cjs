// Read the playback URL exposed by the review's public player.
const { chromium } = require('playwright');
(async () => {
  const [pageUrl, videoId] = process.argv.slice(2);
  const source = new URL(pageUrl);
  if (source.origin !== 'https://store.shopping.yahoo.co.jp' ||
      !source.pathname.endsWith('/'+videoId)) throw new Error('评价页与视频编号不符');
  const browser = await chromium.launch({channel:'chrome', headless:true,
    ...(process.env.REVIEW_PROXY ? {proxy:{server:process.env.REVIEW_PROXY}} : {})});
  try {
    const page = await browser.newPage();
    const [response] = await Promise.all([
      page.waitForResponse(r => {
        const u = new URL(r.url());
        return u.origin === 'https://feapi-yvpub.yahooapis.jp' &&
          u.pathname === '/v1/content/'+videoId && r.ok();
      }, {timeout:45000}),
      page.goto(pageUrl,{waitUntil:'domcontentloaded'})
    ]);
    const data = await response.json();
    const results = [data.ResultSet.Result].flat();
    const choices = results.flatMap(r => [r.VideoUrlSet?.VideoUrl || []].flat());
    const stream = choices.filter(v=>new URL(v.Url).origin==='https://gw-yvpub.yahoo.co.jp')
      .sort((a,b)=>Number(b.bitrate)-Number(a.bitrate))[0];
    if (!stream) throw new Error('评价视频没有可读取的播放地址');
    process.stdout.write(stream.Url);
  } finally { await browser.close(); }
})().catch(()=>{console.error('无法从公开评价播放器取得视频');process.exitCode=1;});
