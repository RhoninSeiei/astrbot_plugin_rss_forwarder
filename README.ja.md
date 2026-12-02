# astrbot_plugin_rss_forwarder（日本語）

[中文](./README.md) | [English](./README.en.md)

`astrbot_plugin_rss_forwarder` は、AstrBot 向けの RSS / RSSHub / Twitter 配信オーケストレーション用プラグインです。複数フィードを取得し、管理画面で構成したルールに従って指定チャットへ配信します。

## 購読管理

プラグイン詳細の「購読管理」から、公開 RSS/Atom URL または alternate フィードを宣言するページを登録できます。既存の配信先を選び、分単位の間隔または5フィールドの cron を指定します。集約、翻訳、画像などの詳細設定は標準設定画面で変更します。

`rss_manage_subscription` は一覧、フィード検出、作成、停止、再開に対応する LLM ツールです。AstrBot 管理者と、ツール呼び出しに対応したモデルおよび人格設定が必要です。配信先が空の場合は現在の会話を使用し、別の会話には事前登録した配信先 ID を指定します。時刻は AstrBot のタイムゾーンに従い、新規タスクは開始前に履歴キャッシュを初期化します。

`subscription_proxy_url` は検出と新規フィードに適用され、既存のプロキシは変更しません。検出は TLS を検証し、標準ポートの公開 HTTP(S) アドレスのみを許可します。認証付きまたは内部フィードには標準設定を使用してください。Web API は AstrBot のプラグイン権限、チャット操作は管理者権限で保護されます。

## QQ 公式アダプターの能動配信

v0.10.0 以降、QQ 公式の WebSocket および Webhook 配信先には、AstrBot コアの明示的な送信受付通知が必要です。標準の AstrBot 4.29.4 と 4.30.0 にはこの機能がないため、QQ 公式への能動配信は保留され、ポーリングと集約の未送信項目およびフィードのカーソルは維持されます。他のアダプターには影響しません。テキストと画像1枚は同じメッセージで送信できますが、複数回の送信が必要なメッセージは保留されます。

## 位置付け

このプロジェクトは [`Soulter/astrbot_plugin_rss`](https://github.com/Soulter/astrbot_plugin_rss) の単純な代替ではありません。現在の主な方向性は次の通りです。

- 再起動後も維持される重複排除
- feed / target / job / 配信方式を管理画面から視覚的に設定
- 起動直後の不安定な環境に配慮した初回遅延と無効 target 抑制
- 将来的な翻訳、要約、Agent によるページ・画像取得の拡張

## 主な機能

- 複数フィード対応（フィード単位で有効/無効）。
- `feeds[].source_type=twitter` による Twitter/Nitter ソース対応。画像と動画の送信を個別に切り替えられます。
- 認証モード：`none` / `query` / `header`。
- ジョブ単位の配信ルーティング（複数 feed + 複数 target）。
- `daily_digests[]` による独立した日報タスク。
- 定期実行：`interval_seconds` 実装済み、`cron` は将来拡張用（現状は interval フォールバック）。
- 起動直後の初回遅延：プラグイン起動後、既定で `45` 秒待ってから最初のポーリングを行います。
- 重複排除・ETag/Last-Modified 永続化。
- 管理コマンド：`/rss list` / `/rss status` / `/rss run` / `/rss pause` / `/rss resume` / `/rss digest run [digest_id]`。
- 3 段階の翻訳チェーン：`LLM -> Google Translate -> GitHub Models`。
- 日報は `text` と `image` の両方に対応し、GUI からプロンプトを調整できます。

## `astrbot_plugin_rss` との主な違い

- 単なる購読取得ではなく、配信オーケストレーションを重視
- 再起動に強い重複排除の永続化
- 管理画面からの feed / target / job 設定
- プラットフォーム未準備時の誤送信や誤再試行を抑える保護
- 将来の LLM / Agent 拡張に向けた構造

## Twitter/Nitter 参考

Twitter/Nitter 統合は [`Ars1027/astrbot_plugin_twitter`](https://github.com/Ars1027/astrbot_plugin_twitter) と、実運用向けフォーク [`RhoninSeiei/astrbot_plugin_twitter`](https://github.com/RhoninSeiei/astrbot_plugin_twitter) を参考にしています。Nitter タイムライン取得、`since_id` カーソル、メディアキャッシュの考え方を本プラグインの実装に取り入れています。

Twitter 専用運用、チャット内でのフォロー管理、リンク認識、合併転送が中心であれば元プラグインが適しています。本プラグインでは Twitter/Nitter を feed の一種として扱い、既存の feed、job、target、重複排除、翻訳、日報処理を共用します。

## 設定

`_conf_schema.json` により、AstrBot のプラグイン管理画面から主要項目を編集できます。

- `feeds[]`
- `targets[]`
- `jobs[]`
- `daily_digests[]`
- `translation.llm_*`
- `translation.google_translate_*`
- `translation.github_models_*`
- `dedup_ttl_seconds`
- `startup_delay_seconds`
- `render_mode` / `summary_max_chars` / `render_card_template`

翻訳の順序は管理画面と実行時で共通です：`LLM -> Google -> GitHub Models`

主な翻訳項目:

- `translation.llm_enabled`
- `translation.llm_provider_id`
- `translation.llm_timeout_seconds`
- `translation.llm_profile`
- `translation.max_input_chars`
- `translation.google_translate_enabled`
- `translation.google_translate_api_key`
- `translation.google_translate_target_lang`
- `translation.google_translate_timeout_seconds`
- `translation.google_translate_proxy_mode`
- `translation.google_translate_proxy_url`
- `translation.github_models_enabled`
- `translation.github_models_model`
- `translation.github_models_timeout_seconds`
- `translation.github_models_token_file`
- `translation.github_models_proxy_mode`
- `translation.github_models_proxy_url`

例:

```json
{
  "translation": {
    "llm_enabled": true,
    "llm_provider_id": "",
    "llm_timeout_seconds": 15,
    "llm_profile": "rss_enrich",
    "max_input_chars": 2000,
    "google_translate_enabled": true,
    "google_translate_api_key": "YOUR_GOOGLE_TRANSLATE_API_KEY",
    "google_translate_target_lang": "zh-CN",
    "google_translate_timeout_seconds": 15,
    "google_translate_proxy_mode": "system",
    "google_translate_proxy_url": "",
    "github_models_enabled": true,
    "github_models_model": "openai/gpt-4o-mini",
    "github_models_timeout_seconds": 15,
    "github_models_token_file": "github.token"
  }
}
```

補足:
- 重複排除状態は AstrBot KV と `data/plugin_data/astrbot_plugin_rss_forwarder/state.json` の両方に保存されます
- `last_success_time` より古い記事は再送せず、既読扱いのみ行います
- `startup_delay_seconds` の既定値は `45` 秒です
- `translation.*` 配下の項目はすべて AstrBot のプラグイン管理画面から設定できます
- `daily_digests[]` は即時配信ジョブと独立して動作し、即時配信を有効にしていない feed でも日報対象にできます
- Twitter feed では `source_type=twitter`、`username` を設定し、必要に応じて `nitter_url`、`proxy_url`、`send_images`、`send_videos`、`max_new_items` を設定します
- `nitter_url` には自前の Nitter サービスも指定できます
- `display_source`、`display_time`、`display_link` はテキスト配信と画像カードの両方に適用されます
- Twitter feed では `send_link=false` により元ツイートリンクだけを非表示にできます。ソースはユーザー名として表示されます
- Twitter feed の既定値は `max_new_items=1` で、毎回最新 1 件だけを取得します。`0` にすると新規ツイートをすべて取得します
- Nitter の詳細ページが一時失敗または制限された場合、そのツイートを越えて `since_id` を進めず、次回以降に再試行します
- Twitter feed は初回有効化時に最新ツイートのカーソルを記録し、その後の新規ツイートのみ配信します
- Twitter リンク認識と合併転送メッセージはこの段階では統合していません

主な日報項目:

- `id`
- `title`
- `feed_ids`
- `target_ids`
- `send_time`
- `window_hours`
- `max_items`
- `render_mode`
- `prompt_template`
- `enabled`

## ソース単位の TLS 検証と診断

`verify_ssl` は `feeds[]` の各ソース設定にあり、`RSS/Atom ソース` と `Twitter/Nitter ソース` の両テンプレートで利用できます。通常は有効のまま使用し、ソースサーバーの身元を検証して通信中のコンテンツ偽装を防いでください。この設定が適用されるのは RSS ドキュメント、Nitter タイムライン、Nitter ツイート詳細のリクエストだけです。記事本文、画像、動画、その他のメディア取得では常に厳格な証明書検証を使用します。

AstrBot v4.24.1 は Plugin Pages をサポートしています。このバージョンでは、入口がページのディレクトリ名 `source-diagnostics` として表示される場合があります。プラグイン i18n に対応した新しい AstrBot では、ローカライズされたタイトル `ソース診断` が表示されます。`プラグイン詳細` から該当する入口を選択してページを開きます。v4.24.1 より前のバージョンでも、ポーリング機能と `/rss probe` コマンドは引き続き利用できます。診断結果では次の 4 モードを使用します。

- `direct_strict`：既定のネットワークを使用し、厳格な証明書検証を行います。
- `proxy_strict`：ソースの `proxy_url` を使用し、厳格な証明書検証を行います。
- `direct_relaxed`：既定のネットワークで証明書検証を無効にし、失敗が証明書に起因するかを確認する場合だけ使用します。
- `proxy_relaxed`：ソースプロキシで証明書検証を無効にし、プロキシ経由の証明書問題を確認する場合だけ使用します。

`relaxed` モードの成功は、証明書検証を無効にするとアクセスできることを示し、証明書に関するセキュリティ上の警告を伴います。通常は厳格な検証を維持し、証明書チェーンの問題を確認してセキュリティ上の影響を受け入れた場合に限り、そのソースの `verify_ssl` を変更してください。ページに表示される推奨設定は自動保存されないため、ソース設定で手動適用します。

旧バージョンの AstrBot またはモバイル管理では、管理者の会話で `/rss probe <feed_id>` を実行して保存済みソースを検査できます。このコマンドは同じモード結果と推奨設定を表示し、ソース設定やポーリング状態は変更しません。

## 翻訳サービスの取得方法

### 1. AstrBot LLM Provider

先に AstrBot 本体で利用可能なモデル提供元を設定し、その後プラグイン管理画面の `translation.llm_provider_id` で対象 Provider を選択します。空欄の場合は、現在のセッションまたは既定 Provider を優先して利用します。

### 2. Google Cloud Translation API Key

Google Cloud Console でプロジェクトを作成し、`Cloud Translation API` Basic v2 を有効化してから、`APIs & Services -> Credentials` で API Key を発行します。発行した Key を `translation.google_translate_api_key` に設定します。

### 3. GitHub Models Token

`models` 権限を持つ GitHub token を作成します。既定では `data/github.token` から読み取り、必要に応じて `ASTRBOT_GITHUB_TOKEN`、`GITHUB_TOKEN`、`GH_TOKEN` でも指定できます。別のファイルを使う場合は `translation.github_models_token_file` を変更します。

## ロードマップ

[ROADMAP.md](./ROADMAP.md) を参照してください。

## 日報機能メモ

`daily_digests[]` は、毎日の業界要約やテーマ別サマリーに向いた機能です。既定の `prompt_template` をそのまま使えますが、管理画面から要約スタイルを調整することもできます。
