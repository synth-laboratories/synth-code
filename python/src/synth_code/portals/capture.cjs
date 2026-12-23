// Render only trusted host HTML. Neither page may reach the network.
const { chromium } = require("playwright-core");
const fs = require("node:fs");
const [chrome, root] = process.argv.slice(2);
async function capture() {
  const browser = await chromium.launch({executablePath:chrome, timeout:8000});
  try {
    const page = await browser.newPage({
      viewport:{width:940,height:700}, javaScriptEnabled:false,
      offline:true, serviceWorkers:"block"
    });
    for (const host of (fs.existsSync(root+"/rex.png") ? ["web"] : ["rex","web"])) {
      const html=fs.readFileSync(root+"/"+host+".html","utf8");
      await page.setContent(html,{timeout:3000});
      await page.screenshot({path:root+"/"+host+".png",timeout:3000});
    }
  } finally {
    await browser.close();
  }
}
capture().catch(() => {process.exitCode=1;});
