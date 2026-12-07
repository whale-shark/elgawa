# Contributing to elgawa

`elgawa` への Issue 報告・プルリクエストを歓迎します。開発に参加する際は、以下の設計原則と手順に沿って進めてください。

## 設計原則

1. **外部 `pip` 依存ゼロ（Python 3.11+ 標準ライブラリのみ）**
   - 実行時・テスト時ともに外部パッケージ依存を追加しないでください。
2. **offline-first**
   - LAN 内で完結して動作することを前提とし、外部ネットワーク断や公式参照データの取得失敗でブリッジが停止しないようにしてください。
3. **事実ベース・捏造禁止**
   - ECHONET Lite のプロパティ名・選択肢・数値範囲・単位は、公式 MRA（Machine Readable Appendix）および機器自身のプロパティマップを権威とします。公開仕様に根拠のないベンダー独自 EPC（`0xF0–0xFE`）の意味・単位・ラベルを推測でコードに埋め込まないでください。
4. **プライバシーとライセンスの境界**
   - 自宅 LAN の実 IP アドレス・MAC アドレス・機器識別番号（`0x83`）・個人名・秘密情報（`.env` / パスワード / トークン）をコード・テスト・ドキュメント・Issue/PR に含めないでください。例示 IP には RFC 5737 文書用アドレス（`192.0.2.x` 等）を使用してください。
   - `data/` 配下の公式参照データ（© KAIT / ECHONET コンソーシアム）はコミットしないでください。

## 開発環境セットアップ

```bash
# 1. 公式参照データを取得（単体テストの実行に必要）
python tools/fetch_mra.py
python tools/fetch_mfr.py

# 2. 単体テストを実行（実機・外部ネットワーク不要）
PYTHONPATH=src python -m unittest discover -s tests
```

## プルリクエスト前の必須チェック

コミット・プルリクエスト前に、以下の 2 つがパスすることを確認してください。

```bash
# 1. バージョン整合チェック（exit 0）
python tools/version_check.py

# 2. 全件単体テスト PASS
PYTHONPATH=src python -m unittest discover -s tests
```

## ブランチ戦略とリリース手順

常設ブランチは `main` 1 本のみのトランクベース運用を採用しています（`develop` ブランチは設けません）。

| 場面 | ブランチ / 操作 | CI・Docker Hub への反映 |
|---|---|---|
| 小規模な修正・ドキュメント更新 | `main` へ直接コミット＆push | テスト通過後、Docker Hub に `:edge`・`:sha-<7桁>` を公開（`:latest` は更新しない） |
| 機能追加・大きな変更・並行作業 | 短命ブランチ（`feat/<内容>`, `fix/<内容>`）で作業し、`main` へマージ後にブランチ削除 | PR 時はテスト（`ci.yml`）のみ実行。Docker Hub へはプッシュしない |
| 安定版リリース | `main` 上でバージョン更新し、SemVer タグ `vX.Y.Z` を push | ソース版数とタグの一致検証・テスト通過後、Docker Hub に `:X.Y.Z`・`:X.Y`・`:latest`・`:sha-<7桁>` を公開（プレリリース `-rc.1` 等は `:latest` を更新しない） |

### リリース手順（SemVer: `X.Y.Z`）

- パッチ（`1.0.x`）: 後方互換のあるバグ修正・小調整
- マイナー（`1.x.0`）: 後方互換のある機能追加・設定項目追加
- メジャー（`x.0.0`）: 設定ファイルや MQTT 契約の破壊的変更

```bash
# 1. 3 ファイルのバージョンを一括更新（pyproject.toml / __init__.py / ha-addons/elgawa/config.yaml）
python tools/bump_version.py 1.0.1

# 2. バージョン整合・全単体テストを確認
python tools/version_check.py
PYTHONPATH=src python -m unittest discover -s tests

# 3. コミットしてタグを push（GitHub Actions から Docker Hub へ自動公開）
git commit -am "v1.0.1 リリース"
git tag v1.0.1
git push origin main --tags
```

## バグ報告・機能提案

- **バグ報告**: 再現手順、Python バージョン、該当機器のクラスコード（例: `0x0130`）、必要に応じて匿名化したログを添えて Issue を作成してください。
- **セキュリティに関する問題**: 公開 Issue ではなく [SECURITY.md](SECURITY.md) の手順に従って報告してください。
