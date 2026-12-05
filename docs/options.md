オプション詳細
===

引数オプションの説明です  

|オプション|説明|使用例|
|:---:|:---|:---:|
|`target=<name>`|原則必須オプションです。<br> 起動ターゲットを指定します。<br> [Dockerfileの格納PATH](../dockerfiles/) 名と一致するものが`name`に入ります。|`target=workbench`|
|`tag=<version>`|起動ターゲットのバージョンを指定します。<br>デフォルトは、`latest`を指定します。自動生成されるバージョンは、`date '+%Y%U'`フォーマットで指定されています。|`tag=202301`|
|`mount=<path>`|コンテナにマウントしたいpathをfull-path指定します。<br> コンテナの同一pathへ**書き込み有りで**マウントされます。|`mount=/var/service/work/`|
|`port=<port>`|コンテナからホストに解放したいポートを指定します。<br> `127.0.0.1:<port>` でホスト側から接続できるようになります。|`port=80`|
|`creater=<name>`|イメージの作成者タグに使用します。<br> 指定がない場合、`hinoshiba`を使用します。|`creater=john`|
|`cname=<name>`|起動するコンテナ名を指定します。<br> 複数のコンテナインスタンスを起動したい時に使用します。|`cname=develop`|
|`autorm=n`|起動したコンテナの停止時自動削除オプションを無効化します。<br> 指定無し時は、自動削除が有効です。<br>値は見ていません。`autorm=y`であっても、`autorm=n`の挙動をします。|-|
|`daemon=n`|起動したコンテナのデーモンオプションを無効化します。<br> 指定無し時は、デーモンオプションが有効です。<br>値は見ていません。`daemon=y`であっても、`daemon=n`の挙動をします。|-|
|`root=y`|起動したコンテナのアタッチユーザをrootにします。<br> 指定無し時は、ローカルユーザのuidを用いてアタッチします。<br>値は見ていません。`root=n`であっても、`root=y`の挙動をします。|-|
|`cmd=<cmd>`|起動したコンテナで実行するコマンドを指定します。<br>コマンドへ引数を与える場合は、`cmd="<cmd> <arg1> <arg2>"`のように`"`で囲います。<br>デフォルトは、/bin/bashです。|`cmd="/usr/bin/init.sh run"`|
|`work_dir=<work directory>`|起動したコンテナが作業場所とするディレクトリを指定します。<br>dockerの-wと等しいです。|`work_dir=/var/service/work/`|
|`localimg=y`|localimgモードで動作します。docker pullをせず、手元のdockerfileをbuild, runします。<br>`cname=localhost creater=localhost`のaliasです。両方指定する場合、本オプションが優先されます。<br>値は見ていません。ローカルビルドを使わない場合は省略してください。|-|

Apple と Docker の `make target=claude` は `claude` を起動します。セッションの権限モードは Claude Code がユーザー設定・管理者設定に従って選びます。今回だけモードを指定するには `make target=claude ARGS='--permission-mode plan'` を使います。既存の `CLAUDE_CMD` で起動コマンドを指定する場合も、その後ろに `ARGS` が続きます。権限確認を省略する `--dangerously-skip-permissions` は、利用者が明示して渡せます。[Claude Code の権限モード](https://code.claude.com/docs/en/permission-modes)・[CLI オプション](https://code.claude.com/docs/en/cli-reference)

Workbench は `work_dir`（`workdir`）を指定すると、そのディレクトリでコマンドやシェルを開始します。ホストのファイルを使うときは、共有済みのディレクトリを選ぶか、作成時に `mount=<path>` も指定してください。作業場所を省略した通常ユーザーのシェルはホームから始まります。`make attach target=workbench root=y` は、その接続だけを root に切り替えます。作成時に `root=y` と `work_dir` を指定した Workbench では、再接続時に作業場所を省略すると元のディレクトリを使います。

名前付きの Claude / Codex に `make attach target=codex cname=<name>` などで再接続すると、通常起動と同じ一般ユーザー、ホーム、作業ディレクトリと CLI のパスを使います。再接続時に CLI やプラグインの初期化を繰り返しません。管理作業で root シェルが必要な場合は attach に `root=y` を追加してください。 `work_dir`（または `workdir`）を明示した場合は、作成時の作業ディレクトリ、AI シェルの `WORK_DIR`、その場所に実際にマウントされたプロジェクトを照合します。別のプロジェクトを開く場合は新しい `cname` を使ってください。作業場所を省略すれば、元のプロジェクトに再接続できます。

全て指定すると、以下のようなイメージになります。  
```bash
$ make target=workbench mount=/var/service/work port=80 creater=john cname=develop autorm=n daemon=n root=y workdir=/var/service/work cmd="/usr/bin/init.sh run"
```

# 使用例

### 起動中のコンテナの横に別インスタンスとしてテストイメージをトライアンドエラーしたい場合
```bash
$ make target=python port=80 cname=develop daemon=n root=y
```

`cname`の値を指定することで、既存インスタンスとは別に起動できます。  
加えて、`daemon=n` することで、確認後に即停止でき、自動削除され便利に扱えます。  
共有するソースを通常の UID で編集する場合は `root` を省略します。管理用シェルが必要なときに `root=y` を指定してください。


### 手元のpythonを雑に試したい
```bash
$ make target=python mount=/home/john/src/pythoncodes/
```

`root=y`オプションをつけないことにより、手元のソースコードに対する一時ファイルの作成などが、同一uidで実行でき、権限問題に悩まされなくなります。  

## 実行環境の選択

| オプション | 説明 |
| --- | --- |
| `engine=auto` | 既定値。Apple silicon / macOS 26 以降は Apple container、それ以外は Docker |
| `engine=apple` / `engine=docker` | 使用する実行環境を明示。イメージとコンテナの保管先は別々 |
| `apple_rootfs=n` / `auto` / `y` | Apple の `workbench`・`claude`・`codex` で配布済み EXT4 を使う。Apple の標準 `linux/arm64` 上の公式 Workbench、または公式 Claude / Codex の最新版では `auto` が既定。その他は `n`（通常の OCI 起動）。`auto` はローカルに通常イメージがあればそれを使い、未取得なら EXT4 を優先する。`y` は配布物を検証できた場合のみ起動する。`localimg` はソースビルドを使う |
| `apple_ai_cache=n` | Apple の公式 AI イメージで、最新版 CLI の検証済み npm アーカイブの保存・再利用を無効にします。既定では prepared ディスクごとに各 CLI の Linux arm64 本体と wrapper を 1 組ずつ保存します。 |
| `auto_install=n` | 未導入の Apple container の自動インストールを無効化。指定しなければ Homebrew 経由、Homebrew がない場合は Apple 公式の署名済み package で導入 |
| `ssh_agent=<socket>` | 転送元の SSH Agent を明示。1Password の Agent にも使用可能 |
| `ssh_agent=n` | SSH Agent の自動転送と子コンテナ向けの Agent ブリッジを無効化。Docker ソケットは独立して指定できます |
| `gpg_files=n` | Workbench の GnuPG 鍵、鍵束、失効証明書、`~/.docker.credential.gpg` の自動共有を省きます。子 Workbench にも引き継ぎます |
| `ssh_files=n` | ホストの `~/.ssh` の自動共有を省きます。Agent を有効にした場合はゲストの `SSH_AUTH_SOCK` で署名できます。子 workbench と新しく生成した言語プロジェクトにも引き継ぎます |
| `ai_build=n` | Claude/Codex 起動前のプロジェクト内スクリプト（`.claude-build`、`.codex-build`）をスキップ。通常は該当ファイルがあればイメージのユーザー初期化前に実行します |
| `docker_socket=<path>` | Docker/Compose 連携用の Unix socket を指定 |
| `docker_ssh_agent=<path>` | Docker daemon 側から見える SSH Agent socket。Apple workbench 内から起動する Docker コンテナへの Agent 転送元を指定 |
| `docker_socket=n` | Workbench・Claude・Codex に Docker ソケットを渡さない。ゲスト内の Make もこの選択を引き継ぐ。子だけに渡す場合は `docker_socket=<path>` を指定 |
| `native_images=<refs>` | Apple workbench から起動を許すローカルイメージ名。空白区切りで 1〜16 個。セッション開始時の digest を固定します |
| `native_project=<dir>` | Apple 子コンテナに `-v "<dir>:/workspace:ro"` で渡せるディレクトリを 1 つ指定します |
| `native_memory=1G` | Mac でセッション開始時に選ぶ Apple 子 VM のメモリ。既定 256 MiB、最大 1 GiB |
| `native_writable=y` | 信頼するイメージで `--read-only` を省略し、一時 VM のルートへ書き込めます |
| `CONTAINER_MEMORY=4g` | Apple container の実行時メモリ。既定値 4 GiB |
| `CONTAINER_BUILD_MEMORY=4g` | Apple container のビルド時メモリ。既定値 4 GiB |

既存の `work_dir` と、上表に記載していた `workdir` はどちらも使用できます。
`creater` の既定値は `hinoshiba` です。`builder` は互換用の別名として使用できます。
`localimg=y` は選択した実行環境でビルドしてから起動し、pull は行いません。

Docker の Workbench は `tag=<タグ>@sha256:<ダイジェスト>` で固定できます。指定したリポジトリのダイジェストと実行する Linux の CPU アーキテクチャをローカルで確認できた場合は、Docker の `--pull=missing` で起動します。未取得のイメージやタグだけの指定、明示的な `make pull` ではレジストリから取得します。
`nocache=n` はビルドキャッシュを有効化します（従来どおり、未指定時は `--no-cache`）。
`autorebuild=n` は週番号の代わりに `latest` をビルドの世代識別に使用します。
Apple のビルド記録は、レジストリを含むリポジトリ名ごとに保存します。既定レジストリを切り替えると、切り替え先でビルドした記録を使います。旧形式の記録は参照しないため、更新後の最初のビルドは各リポジトリで 1 回実行されます。短縮名の既定レジストリを確認できない環境では毎回ビルドします。`creater=<registry>/<namespace>` で明示すると記録を再利用できます。

workbench の `cmd` は従来どおり Bash のコマンドとして評価します。
`cmd='echo "$HOME"; id -u; echo "$$"'` のように外側を単引用符で囲むと、
`$` の式をホストや Make で展開せず、workbench 内のシェルへ渡せます。
他のターゲットでは引数として渡すため、パイプなどを使う場合は
`cmd="bash -c 'echo hello | cat'"` のようにシェルを明示してください。
詳細と検証範囲は [実行環境と互換性確認](./container-runtimes.md) を参照してください。

### Apple の配布済みルートファイルシステム

`make test target=workbench engine=apple apple_rootfs=y cmd='cargo --version'` は、指定した OCI タグの Linux arm64 マニフェストに対応する EXT4 を取得します。対応するインデックスと公開レジストリが必要です。`apple_rootfs=auto` は対応形式がない場合や、プライベートレジストリに認証が必要な場合に通常の取得へ戻ります。

公式の AI イメージでは `make target=claude` と `make target=codex` が、Apple で `AI_TOOLS=latest`（既定）のときにこの自動選択を使います。対応する公開イメージを初めて展開するときは、Mac がその間に npm の Linux arm64 パッケージを取得して SHA-512 を照合します。初期状態の Claude 設定では、標準プラグインの公開 Git ソースも先に取得できます。ゲストには取得に成功したファイルだけを読み取り専用で渡し、一般ユーザーの npm と各 CLI が通常の最新版解決とプラグイン登録を行います。プロキシや独自の取得設定があるとき、または先行取得が間に合わないときは、該当するインストーラーがゲストで取得します。

ディスクと npm の取得速度が異なる場合、Mac は受信量と直近の速度から、完了間近のパッケージを両ツール合わせて最大 3 秒待ちます。起動ログの `npm seed handoff` で各パッケージの状態、受信量、経過時間を確認できます。取得途中のファイルはゲストから見えず、SHA-512 が一致した時点で読み取り専用の共有ディレクトリに現れます。

対応版では、新しいインストール先で公式ラッパーと実行ファイルの両方を利用できます。ゲストが公開 npm の `latest`、Linux arm64 の依存関係、両アーカイブの SHA-512 を照合し、一般ユーザーの npm がインストールします。Claude の公式 `postinstall` もこのゲストで実行します。既存のインストール、独自の npm 設定、配布形式の変更、照合失敗時は通常の npm に戻ります。

Claude と Codex はそれぞれインストール完了後にプラグインを準備します。ECC を初めて導入するときは、レビュー済みの固定コミットから依存の準備を並行し、Claude が登録したコミットと実際のインストール先のマニフェストを再照合してから反映します。ユーザーのコマンドは両方の準備後に起動します。

両ツールの通常の OCI 起動を選ぶには `make target=claude apple_rootfs=n` または `make target=codex apple_rootfs=n` を使用してください。公開版を固定して検証するには `tag=202648@sha256:<公開インデックスの64桁のハッシュ>` を指定できます。

配布物の SHA-256 とサイズを検証してから、`~/Library/Caches/dockerfiles/apple-rootfs-v1` に読み取り専用のテンプレートを保存します。APFS 上で起動ごとに独立した書き込み可能コピーを作成します。キャッシュ済みタグはレジストリの通信障害時にも利用できます。2つのイメージを使う場合、各テンプレートを別々に取得・保存します。Workbench と AI イメージ間でレイヤーを共有する通常の OCI 配布とは、必要な帯域・ディスク量が異なります。

名前付きコンテナは `make stop target=workbench cname=<名前>` で停止・削除できます。`make clean target=workbench engine=apple` は対応するテンプレートと通常イメージを削除します。Apple の短縮名は実行中のサービスの既定レジストリに従います。設定を特定できない場合は、例えば `make clean target=workbench engine=apple creater=docker.io/hinoshiba` のようにレジストリ名まで指定してください。起動中のコンテナは独立したコピーを使います。Apple のルートボリュームとテンプレートが同じ APFS ボリューム上にあり、クローンを作成できることが必要です。

別のタグのキャッシュ記録が壊れている場合も、使用するタグの検証と起動を続けます。所有するタグを特定できるまではテンプレートの自動削除を保留します。該当タグをもう一度オンラインで起動すると記録が更新されます。

Apple workbench の Docker コマンドは `docker_backend=auto|docker` で切り替えます。[実行対象とコマンドごとの変更](container-runtimes.md#通常の-workbench-で-docker-コマンドの実行先を選ぶ)

Apple container 1.0.0 はゲスト用の `/etc/hosts` と `/etc/resolv.conf` をマウント前に生成します。配布済みボリュームで起動する際は、ゲストに実際に割り当てられたアドレス、ホスト名、ゲートウェイと Apple の DNS ドメインを使って、元のエントリポイントを実行する前にこの 2 ファイルを設定します。マウントが設定対象と重なる場合は通常の OCI 起動を選べます。[Apple の起動手順](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/LinuxContainer.swift#L650-L665)・[Apple の名前解決設定](https://github.com/apple/container/blob/1.0.0/Sources/Services/RuntimeLinux/Server/RuntimeService.swift#L215-L230)

ローカルの Apple サービスで、公開済みの両イメージについて SSH 署名、マウント権限、AI のマスク、同時起動と停止時の破棄を再確認できます。使い捨ての HOME・SSH 鍵を用意するテストです。

```sh
release=latest
python3 tests/apple_prepared_root_smoke.py \
  --workbench hinoshiba/workbench:"$release" \
  --ai hinoshiba/claude-codex:"$release" \
  --docker-socket /var/run/docker.sock
```

### Apple 初回セットアップのカーネル取得

同じ Apple の prepared ディスクから起動するたびに、ホストは公式 npm の最新版メタデータを取得し、キャッシュの各アーカイブを SHA-512 で照合します。ゲストには確認できたファイルだけを一時ディレクトリから読み取り専用で渡します。ゲストも独立して最新版と SHA-512 の SRIを確認し、CLI をその VM の一般ユーザーとして導入します。アーカイブはテンプレートごとに最大 4 ファイル（2 本体が各 384 MiB 以下、2 wrapper が各 2 MiB 以下）です。`make clean target=codex engine=apple` で AI イメージとそのキャッシュを回収できます。npm の個別設定、プロキシ、空き容量不足、別ファイルシステムでは再利用を省きます。旧版のアーカイブや破損が見つかった場合は最新版を再取得します。

`apple_rootfs=y` または `auto` を指定して公式 `hinoshiba/workbench`・`hinoshiba/claude-codex` を初めて使うと、空の Apple ストアでは Kata 公式の arm64 カーネル単体アーカイブを利用できます。対象は Apple の有効な推奨設定が Kata 3.28.0 と `opt/kata/share/kata-containers/vmlinux-6.18.15-186` に一致する場合です。既存のストア、カスタム設定、通常の `apple_rootfs=n` は従来の Apple の起動経路を使います。初回の `vminit` はどちらも Apple の通常の取得処理を使います。[Apple の設定](https://github.com/apple/container/blob/1.0.0/docs/container-system-config.md)・[Kata 3.28.0](https://github.com/kata-containers/kata-containers/releases/tag/3.28.0)

検証した Kata の完全版アーカイブは 596,775,193 バイト、同じリリースの単体アーカイブは 15,153,901 バイトでした。カーネル本体はどちらも 16,151,040 バイトで、SHA-256 は `2fe4a58d2885d623bcb4d705900ac8c1d4f02371152da8126b3b00c8c47fc3a1` です。起動ランチャーは Kata の公開 OCI マニフェストと圧縮アーカイブを SHA-256 とサイズで検証し、Apple の `container system kernel set --tar … --binary …` で登録して本体を照合します。単体アーカイブを取得・検証できない場合は Apple の推奨取得を使います。[Kata の配布ワークフロー](https://github.com/kata-containers/kata-containers/blob/3.28.0/.github/workflows/build-kata-static-tarball-arm64.yaml)

`CONTAINER_APP_ROOT` に絶対パスを指定した場合、Make は初回の Apple 起動にこのパスを渡します。同じ macOS ログインで別の Apple ストアが稼働している場合は、そのサービスを切り替えずに終了します。

### Workbench で GNU Screen を使う

`make target=workbench cmd='screen -S work'` で対話端末に Screen を起動します。初回は workbench のシェルを起動し、端末を接続してから指定コマンドを一度実行します。標準のレイアウトは Vim 一窓と Bash 二窓です。ホストに `~/.screen_layout` があれば、その設定を使います。

`Ctrl-T` に続けて `d` を押すと切断できます。`make attach target=workbench cmd='screen -r work'` で同じセッションに戻れます。Screen の全ウィンドウを閉じた後も、workbench には `make attach target=workbench` で接続できます。コンテナのメインプロセスを指定して起動する用途には `make start target=workbench cmd=...` を使います。

旧版で `autorm=n cmd=screen` を指定して作った workbench は、再起動すると当時のメインプロセスを実行します。保存済みのコンテナを残して移行するときは、初回の起動と以後の attach に同じ新しい名前（例: `cname=workbench2`）を指定してください。

## Mac 側の既知アドバイザリを確認する

`make check-mac-security` は任意のローカル検査です。Apple container の正式版 CLI、稼働中の API サーバー、macOS の公式インストーラー記録を別々に表示します。ビルド機能と TCP 転送には、配布パッケージの記録を使います。個別に入れ替えたプラグインや稼働中の転送プロセスの版は未確認です。Docker Desktop は標準の `/Applications/Docker.app` の製品バージョンを確認します。launchd に標準の API サーバーの PID があるときだけ稼働版を問い合わせます。通常の起動にこの検査は入りません。

| 検査項目 | ベンダーが確認した影響範囲 | 修正版 |
| --- | --- | --- |
| Apple container CLI のイメージ起動時の環境変数継承 | 1.2.0 未満 | 1.2.0。[Apple のアドバイザリ](https://github.com/apple/container/security/advisories/GHSA-xwgf-4rc5-p4m4) |
| Apple のビルドコンテキスト外からのファイル読み出し | 1.1.0 以下 | 1.2.0。[Apple のアドバイザリ](https://github.com/apple/container/security/advisories/GHSA-2v2q-4q35-h585) |
| Apple のビルドコンテキスト外のホストパス開示 | 1.2.0 未満 | 1.2.0。[Apple のアドバイザリ](https://github.com/apple/container/security/advisories/GHSA-g57j-434g-5xj2) |
| Apple のビルド中にリンク先が変わった場合のファイル読み出し | 1.2.0 以上、1.6.0 未満 | 1.6.0。[Apple のアドバイザリ](https://github.com/apple/container/security/advisories/GHSA-fqxg-rrf3-358v) |
| Apple の公開 TCP ポートでのホストメモリ消費 | 0.3.0 以上、1.1.0 以下 | 1.2.0。[Apple のアドバイザリ](https://github.com/apple/container/security/advisories/GHSA-wg28-286f-56v6) |
| Docker Desktop でのサードパーティ認証情報のログ記録 | 4.39.0 以上、4.97.0 未満 | 4.97.0。[Docker CNA の CVE-2026-114409](https://www.cve.org/CVERecord?id=CVE-2026-114409)・[修正版の案内](https://docs.docker.com/desktop/release-notes/#4970) |
| Docker Desktop での Docker Hub トークンのログ記録 | 4.43.0 以上、4.94.0 未満 | 4.94.0。[Docker CNA の CVE-2026-123082](https://www.cve.org/CVERecord?id=CVE-2026-123082)・[修正版の案内](https://docs.docker.com/desktop/release-notes/#4940) |

確認できた製品の版が表の範囲に該当する場合は非ゼロで終了します。複数の指摘がある製品には、すべての該当項目に対応する更新先を表示します。標準配置以外、プレビュー版、取得できなかった版は「未確認」です。終了コード 0 は、読み取れた版とこの表の比較で該当がなかったことを表します。Apple の環境変数の判定対象は起動を担当する CLI です。稼働 API サーバーの表示は、更新後に実際に使う組み合わせを確かめるために使えます。
