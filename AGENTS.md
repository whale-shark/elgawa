# AGENTS.md — このプロジェクトで開発を継続するエージェントへの指示

## 1. プロジェクトの概要

- **プロジェクト名: elgawa（えりがわ）** — ECHONET Lite と Home Assistant をつなぐ「縁側」。
  プロジェクト名（`pyproject.toml`）・リポジトリ名・Python パッケージ名（`src/elgawa/`）・CLI コマンド（`elgawa`）・MQTT `base_topic`（既定 `elgawa`）・HAOS アドオンスラッグ（`ha-addons/elgawa/`）はすべて **`elgawa`** で統一する。
- ECHONET Lite 対応の LAN 家電を Home Assistant に接続する**単独ブリッジ**。
  Python 3.11+（3.12 推奨）の **`asyncio` + 標準ライブラリのみ**（外部 `pip` 依存ゼロが設計原則。依存追加はユーザーの明示承認がない限り行わない）。
- 通信: MQTT Discovery（`homeassistant/<domain>/elgawa/<uid>/config`、`uid` は `elgawa-<ip_アンダースコア>_<eoj16進>_<epc16進>` の決定論的 ID。state は retained）。
- 設計アンカー（`docs/architecture.md` と共通）:
  - **offline-first**（LAN 内で完結し、外部ネットワーク断でも動作継続）
  - **識別子は `ip + EOJ`**（応答元ポートは識別子に含めない）
  - **SetC は `write_policy` → レート制限 → 即時 read-back → SQLite 監査**の単一経路
  - **書き込み可否の権威は機器自身の Set マップ**（マップ非回答機器のみ公式 MRA `accessRule` にフォールバック）、**公式 MRA は名称・enum・数値境界・候補 EPC の参照源**（意味や選択肢の推測・捏造は禁止）。

## 2. 真実の出所（矛盾したら必ずこちらを優先）

1. `docs/architecture.md` — アーキテクチャ、プロトコル処理、マッピング規則、MQTT 契約、安全設計の仕様書。
2. `src/elgawa/` および `tests/` — 現行実装と単体テストスイート。
3. `config/config.example.toml` — 設定スキーマと各項目の説明テンプレート（実運用用の `config/config.toml` はローカル専用で `.gitignore` 対象）。
4. `data/mra/`（未コミット・§5 参照）— EPC / クラス意味論の公式データセット。旧い一般解説と矛盾した場合は公式 MRA JSON と ECHONET Lite 規格書（Ver.1.14）を正とする。

## 3. 実装構成と検証ベースライン

- ブリッジ本体（`serve` / CLI）、公式 MRA 自動更新仕様（`update` エンティティ）、内蔵 Web コンソール（`[web]`、REST API + SSE + 単一 HTML UI）、機種別 `quirks` / `vendor_fields`、および HAOS アドオン（`ha-addons/elgawa/`）が実装済み。
- Web コンソールのログ配信（`RingSink`）利用時も標準エラー出力が消えないよう、`ensure_console_logging()` で `StreamHandler` を先に保証する構造を維持すること。
- **開発完了の必須条件**:
  1. `PYTHONPATH=src python -m unittest discover -s tests` が全件 PASS すること。
  2. `python tools/version_check.py` が整合 OK（exit 0）であること。

## 4. LAN 実機検証時の原則（厳守事項）

- **物理的影響のある操作は 1 回ごとにユーザーの明示同意が必須**:
  - 実機への `SetC`（値変更）、稼働中ブリッジプロセスの起動・停止、Web コンソールや API 経由の `scan` / `refresh` / `set` 実行。
  - 読み取り専用確認と、承認済みの `no-op SET`（現在値と同一値の再送による経路確認）のみが安全な検証技法。
- **二重稼働とポート競合の回避**:
  - 同一 `base_topic` で複数インスタンスを同時稼働させると retained Discovery / state を奪い合う。
  - UDP `:3610` は 1 ホスト 1 プロセスのみバインド可能（多くの家電は送信元ポート `:3610` の要求のみ処理する特性がある）。
- **捏造禁止（事実ベース）**:
  - ベンダー固有 EPC の意味・単位・選択肢や、公式 MRA に根拠のないラベルマッピングを推測で作らない。
  - 検証コードに日付や環境依存の実測値をハードコードしない（期待値はローカルデータセットや設定から動的に算出する）。
- **応答がない機器の扱い**:
  - 一時的な休眠や無応答の機器は定期スキャン・ポーリングによる自然復帰に任せ、無理な連続リトライを行わない。
- **報告言語**: 日本語。

## 5. セットアップ手順（clone 後）

```bash
# 1) 前提: Python 3.11+（pip install 不要・外部依存ゼロ）
# 2) 公式参照データの取得（© KAIT / ECHONET Consortium のため Git 管理外）:
python tools/fetch_mra.py     # data/mra/（単体テストの実行に必要）
python tools/fetch_mfr.py     # data/mfr/（メーカー名自動解決用。未取得時はフォールバック）
# 3) ローカル設定を作成（コミット禁止・秘密情報をチャットに出さない）:
cp config/config.example.toml config/config.toml
# 4) テストとバージョン整合の確認:
PYTHONPATH=src python -m unittest discover -s tests
python tools/version_check.py
```

Windows PowerShell で実行する場合は `$env:PYTHONPATH="src"; $env:PYTHONIOENCODING="utf-8"; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8` を設定し、CLI のカンマ区切り引数（`--epc "0x80,0x90"` 等）は必ず引用符で囲むこと。
単体テストは `discover -s tests` を使う（`tests/` に `__init__.py` を置かない構成のため）。

## 6. 常用コマンド

| 用途 | コマンド |
|---|---|
| 単体テスト全件 | `PYTHONPATH=src python -m unittest discover -s tests` |
| バージョン整合検査 | `python tools/version_check.py`（`pyproject.toml` / `src/elgawa/__init__.py` / `ha-addons/elgawa/config.yaml` の一致検証。`--tag vX.Y.Z` でタグ照合） |
| ブリッジ起動 | `PYTHONPATH=src python -u -m elgawa serve --config config/config.toml`（二重稼働確認後） |
| 登録機器一覧（ローカル DB） | `python tools/devices.py --config config/config.toml` |
| 単発 EPC probe（GET のみ） | `python tools/epc_probe.py …` |
| no-op SET 経路確認 | `python tools/noop_check.py …`（既定は送信しない dry-run） |
| ベンダー EPC バイト挙動分類 | `python tools/vendor_block.py --ip <ip> [--epc f2 …] [--days 1]`（HA 履歴 GET のみ） |
| HA 整合検証（汎用） | `python tools/ha_check.py` |
| Docker ビルド検証 | `docker build .` |

## 7. リポジトリの決まりごと（公開境界・プライバシー保護）

- **機能変更時は関連箇所を一式で更新する**: 実装・単体テスト・該当ドキュメント（`docs/architecture.md` / `README.md` / `config/config.example.toml`）。編集後の Markdown は見出し飛びや破損がないか読み直すこと。
- **Git 管理外ファイル**: `data/`（第三者著作物）・`var/`（実行時 DB／ログ）・`captures/`・`config/config.toml`・`.env` は `.gitignore` 対象であり、絶対にコミットしない。アドオンのコンテナイメージにも `data/` は同梱しない（起動時に未配置であれば自動取得する設計）。
- **個人情報・家庭環境・現環境情報の記載禁止（最重要）**:
  - コード・テスト・設定例・ドキュメント・コミットメッセージのすべてにおいて、**個人名、自宅 LAN の実 IP（末尾オクテット含む）、MAC アドレス／識別番号（`0x83` 固有部）、メーカー名・型番・部屋名・導入機器構成、稼働ホスト環境（使用中の他ツールとの併走状況、OS／ホスト構成、家庭固有の積算値等）を一切記載しない**。
  - 例示やテストで使う IP アドレスは RFC 5737 文書用アドレス（`192.0.2.x` 等）の汎用番号のみを使用する。
  - 公開仕様（MRA）外のベンダー独自 EPC（`0xF0–0xFE`）についても、特定機種の EPC 番号一覧・バイト長・オフセット・ペイロード値・解析結果は記載しない（汎用機構である `vendor_probe` / `vendor_fields` / `tools/vendor_block.py` の仕様のみ記載可）。
- **コミット規約**: 日本語メッセージで実装・変更内容を簡潔に記述する（1 変更 1 コミット）。
