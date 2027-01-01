const code = location.hash.slice(1);
history.replaceState(null, "", "/login");  // 登录码不留在地址栏和历史里

async function login() {
  if (!code) throw new Error("链接里没有登录码，请在终端运行 ens web");
  const r = await fetch("/login", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }),
  });
  if (!r.ok) throw new Error((await r.json()).error);
  location.replace("/");
}

login().catch((e) => { document.getElementById("status").textContent = e.message; });
