# Saya AdBlock for Loon

把多个上游的去广告规则压成一份**去重且后缀吸收过**的清单，GitHub Actions 每天自动重建，直接给 Loon 订阅。

## 文件

| 文件 | 规则数（约） | 用途 |
| --- | --- | --- |
| `dist/adblock-full.list` | 29 万 | 全量，命中率最高，体积 ~10 MB |
| `dist/adblock-lite.list` | 2.5 千 | 社区精选的 App / 小程序广告域名，轻量 |
| `dist/adblock-whitelist.list` | 5 | 上游标为 DIRECT 的放行域名，**必须一起挂**，否则会误杀极光/短信 SDK |
| `dist/meta.json` | — | 每次构建的来源状态、条数、校验值 |

## 用法（Loon）

配置里 `[Remote Rule]` 加三行（`<owner>` 换成实际仓库所有者）：

```ini
https://raw.githubusercontent.com/<owner>/loon-adblock/main/dist/adblock-full.list, policy=REJECT, tag=adblock, enabled=true
https://raw.githubusercontent.com/<owner>/loon-adblock/main/dist/adblock-lite.list, policy=REJECT, tag=adblock, enabled=false
https://raw.githubusercontent.com/<owner>/loon-adblock/main/dist/adblock-whitelist.list, policy=DIRECT, tag=adblock-wl, enabled=true
```

* `full` 与 `lite` **二选一**，另一个 `enabled=false`。
* 白名单那行必须排在前面且开着，`DIRECT` 只会被用于放行。
* 走 jsDelivr 更快：把 `https://raw.githubusercontent.com/<owner>/loon-adblock/main` 换成 `https://cdn.jsdelivr.net/gh/<owner>/loon-adblock@main`。
* Loon 规则优先级：本地 `[Rule]` > 插件 > 订阅，所以本地写的规则永远压得住这份清单。

换上新清单后，原来单独挂的 `adblockloon.list`、`adrules.list`、`rejectAd.list`、`blockAds.plugin`、`BlockAdvertisers.lpx`、`Block_HTTPDNS.lpx`、`Remove_ads_by_keli.lpx` 都可以关掉，避免重复。

## 怎么合并的

1. **抓取**：带 Loon 的 UA（部分站点会 403），主地址失败自动切备用地址。
2. **解析**：四种写法都吃 —— 两字段 `TYPE, VALUE`、三字段 `TYPE, VALUE, POLICY`、纯域名 hosts（`0.0.0.0 域名`）、AdGuard/ABP 整域规则（`||域名^`）。
3. **精确去重**：同一 `(类型, 值)` 只留一条；`DIRECT` 与 `REJECT` 冲突时白名单优先。
4. **后缀吸收**：已有 `a.com` 的规则，`b.a.com` 的子域规则全部删掉。全量版这一步能省约 4.6 万条（`www.` 前缀的子域规则基本都在这一步被吃掉）。
5. **校验**：全量低于 15 万条、或比上次跌破 80%，构建直接失败，不会把半截清单推出去。

## 本地构建

```bash
python3 scripts/build.py --sources sources.json --out dist
```

只依赖标准库，无需安装任何包。

## 来源与许可证

清单是从以下项目合并派生而来，版权归各自作者：

- [217heidai/adblockfilters](https://github.com/217heidai/adblockfilters) — GPL-3.0
- [adrules.top](https://adrules.top)
- [fmz200/wool_scripts](https://github.com/fmz200/wool_scripts) — `blockAds.plugin` / `rejectAd.list`
- [kelee.one](https://kelee.one) — `BlockAdvertisers` / `Block_HTTPDNS` / `Remove_ads_by_keli`
- [StevenBlack/hosts](https://github.com/StevenBlack/hosts) — MIT，诈骗/钓鱼长尾域名
- [AdguardTeam/AdguardFilters](https://github.com/AdguardTeam/AdguardFilters) — GPL-3.0，`BaseFilter/sections/adservers.txt`

本仓库只做格式归一与去重，构建脚本以 MIT 发布。转发/二次分发请遵守上游许可证。

## 选源说明

试过但**没并进来**的源，以及原因：

- `v2fly/domain-list-community` 的 `category-ads`（经 `yuumimi/rules` 转成 Loon）：8,389 条，和本清单只重叠 3.2%，看着像白捡，但里面混着 `youtube.gr`、`vscode.dev`、`googlemail.com`、`cpanel.alihealth.com.cn`，还有 438 条 `certs-lb.apple.com.akadns.net`、`init-p01md-lb.push-apple.com.akadns.net` 这种证书/推送端点 —— 那是分流规则，拿来拦截会误伤。
- `OISD small`：63,134 条里只新增 2,562 条（96% 已被覆盖），说明主流广告域名这块已经饱和，再堆量只是长尾噪声。
- `1Hosts Lite`、AdGuard CNAME trackers：几十万条里大量是 `0--skitch--0.tt.omtrdc.net` 这类通配展开出来的垃圾域名，收益低、体积大。
- `adrules.top/malware.txt`：返回的是 HTML 页面（SPA），拿不到纯文本。

判断标准就一条：**新增的规则必须是「拦了没副作用」的**。宁可少几万条，也不要为了数字好看去拦 Apple 的推送和证书。
