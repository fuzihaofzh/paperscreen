# PaperScreen

学术论文爬取与浏览工具，支持顶级会议和 arXiv 预印本的论文检索、引用数统计和机构信息聚合。

## 功能

- 支持 20 个顶级会议（NeurIPS, ICML, ICLR, CVPR, ACL, KDD 等）和 11 个 arXiv 分类
- 通过 Semantic Scholar Bulk API 和 arXiv API 抓取论文数据
- 自动补充引用数和作者机构信息
- SQLite 本地缓存，避免重复抓取
- 实时进度显示，支持搜索、排序、分页
- CSV 导出

## 技术栈

- **后端**: Python / Flask
- **前端**: 原生 HTML/CSS/JS（Solarized Light 主题）
- **数据库**: SQLite
- **数据源**: Semantic Scholar API, arXiv API

## 快速开始

```bash
./start.sh
```

启动后访问 http://localhost:5555

## 手动安装

```bash
pip install flask requests
python app.py
```

## 使用说明

1. 选择 Venue（会议/arXiv 分类）和 Year
2. 点击 **Scrape Papers** 开始抓取
3. 抓取完成后可搜索、排序、导出 CSV
4. 已抓取的数据会缓存到本地数据库，下次直接加载
