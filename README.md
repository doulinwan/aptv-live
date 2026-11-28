# APTV 直播源自动维护

每天北京时间 05:30 由 GitHub Actions 自动抓取多个公开上游源，合并去重后输出 APTV 可订阅的 `out/tv.m3u`。

## 订阅地址

```
https://raw.githubusercontent.com/doulinwan/aptv-live/main/out/tv.m3u
https://cdn.jsdelivr.net/gh/doulinwan/aptv-live@main/out/tv.m3u
```

两个地址指向同一个文件，国内访问 jsDelivr 通常更稳；哪个快用哪个。

## APTV 里怎么用

1. APTV → 设置 → 直播源 / 数据源 → 添加 → 类型选 **M3U** → 粘贴上面的地址 → 保存
2. 回直播页刷新，频道分组：央视频道 / 卫视频道 / 港台频道 / 电影 / 体育 / 少儿 / 纪录 / 音乐 / 地方频道 / IPv6专区
3. 同一频道最多 4 条线路，第一条不通自动换下一条（APTV 里手动切）；带 `catchup` 属性的频道支持回看

## 上游源

| 源 | 说明 |
|---|---|
| Kimentanm/aptv | APTV 作者维护的精选源 |
| vbskycn/iptv | IPv4 主，央卫 + 地方 + 电影 |
| Guovin/TV | 覆盖面最大（1600+），大量地方台 |
| fanmingming/live (ipv6) | 需 IPv6 网络，单独归到「IPv6专区」 |

## 本地跑

```bash
python3 build.py                          # 只合并
python3 build.py --check 4 --threads 32   # 在当前网络抽检每频道前 4 条，剔除死链
```

`--check` 必须在**国内网络**下跑：在境外机器抽检，国内源会大面积误判（实测境外节点存活率仅 23%，多为国内线路在境外不通）。

## 为什么合并阶段不判死链

Actions 的 runner 在境外，过滤会误杀国内线路。质量靠三件事保证：上游本身在维护、同频道按源优先级排序、每频道 4 条备选。

若要进一步减少死链，可在国内机器加一步：

```bash
python build.py --check 4
```

再用 GitHub API 把 `out/tv.m3u` 覆盖上去（需要 PAT，可另开一条计划任务）。
