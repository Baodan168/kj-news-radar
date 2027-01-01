# 跨境雷达｜页面架构

首页由 `index.html` 和 `assets/` 渲染，读取 `data/` 下的公开资讯。`latest-24h.json` 是滚动时间窗口，`daily-digest.json` 是摘要，两者条数不必相同。

页面由 GitHub Pages 从 `master` 发布。仓库中的更新工作流仅供手动触发，不是定时数据源。
