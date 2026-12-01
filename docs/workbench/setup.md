workbench 利用準備
===

# 0. 実行環境

ホストに Python 3 を用意して `make install` を実行します。
Apple silicon / macOS 26 以降は Apple container を、それ以外は Docker を選択します。
Docker / Compose / devcontainers をコンテナ内で使うための Docker daemon も必要です。
[実行環境の詳細と 1Password の SSH Agent 転送](../container-runtimes.md) を参照してください。

# 1. 設定ファイルの設置

必要に応じて、任意のもののみ追加  

## 1.1. docker.credential.gpg の用意
dockerのtokenを暗号化したもの

1. 認証情報ファイルの作成
	```bash
	echo -n "<username>:<token>" > ~/.docker.credential
	```
2. PGPで暗号化する
	```bash
	gpg -r <id> -e ~/.docker.credential
	```
3. 平文ファイルを削除する
	```bash
	rm ~/.docker.credential
	```

## 1.2. SSH設定ファイルの設置(`~/.ssh`)

## 1.3. PGPの設定(`~/.gnupg`)
* https://www.hinoshiba.com/public_docs/it/ope/create_gpg.html

## 1.4. gitの設定(`~/.gitconfig` の設置)
* https://www.hinoshiba.com/public_docs/it/ope/append_gpg_onGit.html

## 1.5. muttの追加設定の用意

1. `~/.muttrc.passwords.gpg` を作成する
	1. `~/.muttrc.passwords` を作成し、パスフレーズを登録する
		```
		set imap_pass="<password>"
		set smtp_pass="<password>"
		```
	2. PGPで暗号化する
		* `gpg -r <id> -e ~/.muttrc.passwords`
	3. 平文ファイルを削除する
		* `rm ~/.muttrc.passwords`
2. `~/.muttrc.add`
	* 基本設定
		```
		set imap_user = "<imap_user>"
		set ssl_starttls=yes
		set folder = "<imap_server>"
		set smtp_url = "<smtp_server>"

		set realname="<email address>"
		set from="<email address>"
		my_hdr Return-Path: <email address>
		```
	* PGP署名する場合は以下
		```
		set pgp_autosign = yes
		set pgp_replysign = yes
		set pgp_verify_sig = yes
		set pgp_timeout = 0
		unset pgp_strict_enc
		set pgp_sign_as="<key id>"
		```
3. `~/.muttrc.signature`
	* 任意の、メール末尾の文字列

## 1.6. screenレイアウトの作成

1. `~/.screen_layout` を作成する
	* layout 用として読み込みを行うscreenカスタマイズを指定できます
	* 未作成の場合、[標準のテンプレート](../../dockerfiles/workbench/dotfiles/screen_layout)が読み込まれます
		* 作成するサンプルとしても、参考に.

### Vim のツリー表示と端末設定

iTerm2 から workbench を開いたとき、GNU Screen の外側では接続元が提供する `TERM` を使います。標準設定の Screen 内では `echo "$TERM"` が `screen-256color` になり、Vim が Screen の対応する描画命令を選べます。`Ctrl-E` で NERDTree を開けます。Screen の分割領域に Vim の端末検出用文字が残るのを防ぐため、Screen 内ではカーソル位置を問い合わせる起動時テストを省きます。標準設定は曖昧幅の文字を1セルで表示します。iTerm2 と独自レイアウトの `cjkwidth on` で2セル表示を使う場合は、Vim 側でも `set ambiwidth=double` を指定してください。

Screen のウィンドウタイトルには ASCII のファイル名を `[note.txt]` のように表示し、制御文字は `^I` などの表記にします。無名バッファと、日本語など ASCII 以外を含むファイル名のタイトルは `vim` です。GNU Screen が UTF-8 のタイトルを幅の途中で切り詰めて描画を崩すためです。Vim のステータス行と NERDTree では元のファイル名を確認できます。

# 2. 作業用ディレクトリを掘る

|path|説明|
|:---:|:---|
|`~/work/`|作業データの共有|
|`~/.shared_cache/`|n回起動であっても保存が必要なキャッシュが保存される|
|`~/.shared_ai_cache/`|Claude Code / Codex の状態 (`.claude`, `.codex`, `.claude.json` 等) の集約先。host のデフォルトの `~/.claude*` / `~/.codex*` を汚さないため分離している。`make install` で作成される|

# 3. docker設定の、キーbind変更

1. `~/.docker/config.json` へ、以下のエントリを追加する
	* `{ "detachKeys": "ctrl-\\" }`

# 4. 各種設定ファイルの変更(任意)

* [workbench/dotfiles](../../dockerfiles/workbench/dotfiles) が基本設定なので、好みの設定に変更します
