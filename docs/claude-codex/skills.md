claude-codex 標準skills (plugins)
===

`make target=claude` / `make target=codex` で起動する `claude-codex` イメージには、
起動時に「標準skills」として、Claude Code / OpenAI Codex の公式およびコミュニティ製 plugin を
自動セットアップする仕組みを入れています。

> **用語の区別:** このページの「標準skills」は marketplace の **plugin** のことです。
> coding のノウハウを `SKILL.md` 形式で書き溜める **Agent Skills** は
> [coding-knowhow skills](./coding-skills.md) を参照してください。

## 何が入るか

コンテナ起動時 (`exec_user.sh` の `setup_startup_tools`) に
[`setup_skills.sh`](../../dockerfiles/claude-codex/setup_skills.sh) が実行され、
以下を **冪等 (idempotent) かつ best-effort** で導入します。

### Claude Code 側

| plugin | marketplace (source) | 用途 |
| --- | --- | --- |
| `codex` | `openai/codex-plugin-cc` (OpenAI公式) | Claude Code から Codex を叩く。`/codex:review`, `/codex:adversarial-review`, `/codex:rescue`, `/codex:status` ほか |
| `ecc` | `affaan-m/ECC` (コミュニティ製、確認済み commit に固定) | 再利用できる skills / agents / commands。[設定と無効化](everything-claude-code.md) |
| `security-guidance` | `anthropics/claude-plugins-official` (Anthropic公式) | コード生成と同時にセキュリティレビューを行う公式 plugin。injection / unsafe deserialization / 危険なDOM API / ハードコードされた secret などを検出 |

### Codex 側

| plugin | source | 用途 |
| --- | --- | --- |
| `cc-plugin-codex` | `sendbird/cc-plugin-codex` (Apache-2.0) | Codex から Claude Code を叩く。`$cc:review`, `$cc:adversarial-review`, `$cc:rescue`, `$cc:status` ほか |

> Codex 側は plugin ファイルの配置までを自動化します。Codex を初回起動したあと、
> Codex 内で一度だけ `$cc:setup` を実行して認証・配線を完了させてください。
>
> この `$cc:setup` は忘れやすいため、`make target=codex` で **Codex を起動する直前に
> 画面へリマインダーを表示**します（未完了のときのみ）。完了してリマインダーを消したい
> 場合は、コンテナ内で次を実行してください。
>
> ```sh
> touch ~/.codex/.cc-plugin-codex.ready
> ```

## メンテナンス継続性 (なぜ起動時セットアップなのか)

* コンテナ内の `~/.claude` / `~/.codex` は host の `~/.shared_ai_cache/` 配下 (`~/.shared_ai_cache/.claude`, `~/.shared_ai_cache/.codex`) からマウントされ永続化されるため、導入状態はホスト側に残ります。
	* host のデフォルトの `~/.claude*` / `~/.codex*` は使わないので、ホスト直の設定には影響しません。
* 起動のたびに `setup_skills.sh` を流すことで、plugin 集合を常に収束させます
  (導入済みなら高速に no-op)。
* イメージ自体は週次で再ビルドされ、`@openai/codex` と `claude` 本体は既定で起動毎に更新されるため、
  基盤CLIも新しい状態を保てます。

これにより「公式の更新に追従しやすい形」で plugin を追加・維持できます。

## 繰り返し使う CLI のインストール

`AI_TOOLS=latest` が既定です。各起動で両方の公式 npm パッケージの最新版を取得します。両 CLI をゲスト一般ユーザーで並行してインストールします。Claude は `~/.local`、Codex はコンテナ内専用の `/run/dockerfiles-codex` を使います。同じ Mac で何度も起動する場合は、両方のターゲットで次の設定を利用できます。

```sh
make target=codex AI_TOOLS=cached
make target=claude AI_TOOLS=refresh
```

`cached` はイメージ内の Codex を使い、Claude は初回に公式 npm パッケージからゲストユーザー権限で取得します。動作確認した Linux 実行ファイルをホストの `~/.shared_ai_cache/.claude/.dockerfiles-tools/<arch>/claude` に保存します。次回から CLI インストーラーへの通信を省略します。Codex は AI イメージを更新すると切り替わります。[Claude の npm 配布](https://code.claude.com/docs/en/setup#install-with-npm)

`refresh` は Claude を再取得します。新版の `--version` が成功してから保存先を切り替えるため、取得に失敗した場合も `cached` で直前の版を起動できます。異なる VM の初回起動が重なるとそれぞれダウンロードすることがあります。中断後も同じコマンドを再実行できます。キャッシュ利用時は Claude の自動更新を抑止します。

`AI_TOOLS=on-demand` は使い捨ての VM や空のユーザーキャッシュから、片方の CLI を先に使いたい場合に指定できます。

```sh
make target=codex AI_TOOLS=on-demand
make target=claude AI_TOOLS=on-demand
```

開始時に同梱のローカル skills を両方に配線します。最初の `codex` 呼び出しではイメージ内の Codex と Codex 側のプラグインを、最初の `claude` 呼び出しでは `cached` と同じユーザーキャッシュと Claude 側のプラグイン（ECC を含む）を準備します。片方からもう片方を呼んだ場合も同じです。片方だけならもう片方のダウンロードを省けます。両方使う場合、先送りした処理は二つ目の初回呼び出しで行います。

起動ごとに最新版を使い、先に選んだ CLI だけを準備する場合は `AI_TOOLS=on-demand-latest` を指定します。最初の呼び出しで公式 npm の最新版とその CLI のプラグインを導入し、同じコンテナでの次の呼び出しはインストール済みの実行ファイルを使います。もう一方も最初に呼び出したときに最新版を取得します。両方をすぐ使う場合は既定の `latest` が並行して準備します。どのモードも同じ開発ツールチェーンとマウント設定を使います。

```sh
make target=codex AI_TOOLS=on-demand-latest
make target=claude AI_TOOLS=on-demand-latest
```

初回準備はゲスト一般ユーザーで実行し、同じ VM で同じツールを同時に呼ぶ場合は順番を待ちます。CLI の取得に失敗したときは失敗を呼び出し元に返します。プラグインだけ失敗したときは CLI を起動し、その VM 内の次の呼び出しで再試行します。完了したツールは VM 内で実行ファイルへ直接リンクされます。空のキャッシュから CLI だけを使う場合は `SKILLS_BOOTSTRAP=0` も指定できます。

プラグインとローカル skills は各モードで下記の環境変数に従います。イメージ取得、プラグイン導入、AI サービスの利用に必要な通信はそれぞれの設定に従います。

### Apple ホストでの実測

macOS 26.5.2 / arm64、Apple container 1.0.0 で候補の Linux arm64 イメージをロードし、`make test target=codex` の開始から両 CLI の `--version` とローカル skills の確認、VM の終了まで測定しました。ホストの認証情報を使わず、外部プラグインには導入済みのテスト状態を用意しました。

| 条件 | 実時間 | 起動時に実行した CLI インストール |
| --- | ---: | --- |
| `latest`（3 回の中央値） | 17.92 秒 | 毎回 Codex と Claude |
| `cached` 初回 | 6.94 秒 | Claude のみ |
| `cached` 2 回目以降（3 回の中央値） | 1.96 秒 | 0 回 |

繰り返し起動の所要時間は 89.1% 減りました。Claude はどちらも 2.1.332、Codex は `latest` が 0.172.0、イメージ同梱版が 0.169.0 でした。ダウンロード済みの対応イメージで再計測できます。

```sh
python3 tests/benchmark-ai-tools.py --creater hinoshiba --tag latest
```

## 制御 (環境変数)

`make` 実行時に環境変数で挙動を変えられます (Makefile が `docker run` へ引き渡します)。

```sh
# 標準skills のセットアップを完全に無効化する
SKILLS_BOOTSTRAP=0 make target=claude

# 既に導入済みでも強制的に再インストール / plugin update する
SKILLS_REFRESH=1 make target=claude
```

| 変数 | 既定 | 説明 |
| --- | --- | --- |
| `SKILLS_BOOTSTRAP` | `1` (有効) | `0` でこのセットアップを丸ごとスキップ |
| `ECC_BOOTSTRAP` | `1` | `0` で ECC の導入・更新だけをスキップ（導入済み plugin は削除しない） |
| `SKILLS_REFRESH` | `0` | `1` で sentinel を無視して再インストール / 更新 |

冪等性のための sentinel:

* Claude: `~/.claude/.standard-skills.bootstrap`
* Codex: `~/.codex/.cc-plugin-codex.bootstrap`

このファイルを消すか `SKILLS_REFRESH=1` を付ければ再セットアップされます。
導入に失敗した場合は成功状態を保存せず、次回起動で再試行します。
ECC の状態・初期 hook 設定は [ECC の説明](everything-claude-code.md) を参照してください。

## 参照

* Claude Code Plugins: <https://code.claude.com/docs/en/plugins-reference>
* security-guidance (公式): <https://code.claude.com/docs/en/security-guidance>
* openai/codex-plugin-cc: <https://github.com/openai/codex-plugin-cc>
* sendbird/cc-plugin-codex: <https://github.com/sendbird/cc-plugin-codex>
* anthropics/claude-plugins-official: <https://github.com/anthropics/claude-plugins-official>


## 空のホームでの ECC 取得

最初の Claude 起動では、標準マーケットプレイスの登録中に ECC の固定リリースをコンテナ内の一時ディレクトリへ浅く取得します。タグのコミットがレビュー済み SHA と一致したときだけ、Claude の通常のプラグインインストーラーがこのコピーを使います。インストール元として記録される URL と SHA、導入後の依存ロック確認、フックの設定は従来と同じです。既存の設定・独自の Git URL 書き換えや通信・認証ポリシー・ECC 無効指定がある場合は先行取得を省きます。先行取得に失敗した場合は従来の固定 SHA からインストールします。
