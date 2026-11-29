# envcast — 我的私人环保电台

每天自动抓环保新闻 → AI写口播稿 → 合成配音，做成**私人播客**。
每天两集：**通勤版**（早7点，约12分钟，正常语速）＋**睡前版**（晚9点，约20分钟，慢速催眠）。
所有节目存成一个列表，想听哪集点哪集，也能随时补往期。

信源：生态环境部要闻、中国水网、中国固废网、中国大气网、量子位（筛AI×环保）。

---

## 一次性部署（约15分钟，全程网页操作）

**第1步：建仓库**
GitHub 右上角 + → New repository → 名字填 `envcast` → 选 **Public**（Pages 免费版要求公开；内容只是新闻摘要，没有隐私）→ Create。

**第2步：上传文件（网页上传）**
把本文件夹里的东西传上去：`envcast.py`、`requirements.txt`、`README.md`、`docs/index.html`、`.github/workflows/envcast.yml`。
⚠️ 老坑提醒：网页上传后**逐个点开文件确认不是空的**（之前出过上传显示成功但内容为空的情况）。

**第3步：填LLM钥匙**
仓库 → Settings → Secrets and variables → Actions → New repository secret：
- Name 填 `LLM_API_KEY`，Secret 填你的 **DeepSeek** key（sk-开头）
- 可选：`LLM_MODEL`（默认 `deepseek-flash`；想换旗舰填 `deepseek-v4-pro`）

**第4步：开Pages**
Settings → Pages → Source 选 `Deploy from a branch` → Branch 选 `main`、目录选 `/docs` → Save。

**第5步：首跑验证**
Actions → 左侧 envcast → Run workflow → edition 选 `sleep`、offset 填 0 → Run。
约3-5分钟跑完。看到绿灯后，打开 `https://你的用户名.github.io/envcast/` 应该能看到这一集。

## 手机上订阅（每天自动更新）

1. 安卓装开源播客App **AntennaPod**（应用商店或 GitHub 下载）
2. 首页 → 添加播客 → **使用RSS地址** → 粘贴：
   `https://你的用户名.github.io/envcast/feed/podcast.xml`
3. 推荐App内设置：
   - 全局：**定时停止播放** 30分钟（睡前刚需）
   - 通勤版单集：倍速 1.2x

不想装App时，浏览器打开 `https://你的用户名.github.io/envcast/` 也能直接播。

## 补节目 / 多生成几集

Actions → Run workflow → offset 填 1（昨天）、2（前天）…就能补往期（政策类新闻能补，纯行业动态类旧新闻有限，补太早内容会偏薄）。

## 调音色/语速

改 `envcast.py` 开头的 `STYLES`：`rate` 语速（睡前版现在 -28%，嫌慢改 -20%）、`voice` 音色（换男声 `zh-CN-YunjianNeural`）。

## 排查

| 症状 | 看哪 | 说明 |
|---|---|---|
| Actions 红灯 | Actions 运行日志 | 把日志发给ZCode；`信源抓取`一行能看到哪个源失败 |
| 某源0条 | run日志 | 单个源挂了不影响出节目；两个以上挂了再修 |
| 播客App订阅失败 | feed/podcast.xml | 确认Pages已生效（浏览器能打开这个xml） |
| 音频点不开 | episodes文件 | 确认Settings→Secrets之外无需其他配置，看Actions是否提交了mp3 |

## 状态（2026-11-29）

- ✅ 已本地实测：5个信源抓取（125条候选/日）、Edge-TTS配音（睡前版=云健男低音-28%语速，通勤版=云希+10%）、DeepSeek key有效性
- ⏳ 待首跑验证：DeepSeek文稿生成、GitHub Actions 全链路、Pages订阅
