## 数据模板
- 本地部署时把这里的 `*.json` 与 `tags.toml` 拷进 `data/`（见 [07 · 配置与部署](../docs/07-配置与部署.md)）。


### CDN 直链
```text
https://cdn.jsdelivr.net/gh/DowneyRem/FurryReadingBot@main/data.example/furry_authors.json
```

```text
https://cdn.jsdelivr.net/gh/DowneyRem/FurryReadingBot@main/data.example/black_authors.json
```

- `furry_authors.json` `black_authors.json` 由私有数据仓库每 8 小时覆盖推送
- 两份名单变动后
  [`purge-cache.yml`](../.github/workflows/purge-cache.yml) 会自动 purge jsDelivr CDN 缓存
