# 发布签名

release 包沿用 **debug keystore** 签名（`applicationId` 是自用包名，没上架商店）。
换机器、重新生成 debug keystore 都会导致证书变化，老用户就无法覆盖安装，所以这把文件必须长期保管。

## 证书指纹（当前这把）

```
主体 DN : C=US, O=Android, CN=Android Debug
SHA-256 : 34eabaf3f9fc8219d8244372a7a3757dd36ddffbbfa176293fa3c8a81dc23fcf
```

2026-12-04 实测核对：`0.34 / 0.46 / 0.60 / 0.64 / 0.67 / 0.68` 全部是这一把。
也就是说 `D:\share` 里从 0.34 起的历史包可以互相覆盖安装。

## 本地配置

在 `android/` 下放两个**不入库**的文件（都已在 `.gitignore` 里）：

```
android/key.properties
  storeFile=sakura-release.jks
  storePassword=android
  keyAlias=androiddebugkey
  keyPassword=android

android/sakura-release.jks
```

没有 `key.properties` 时 `android/app/build.gradle.kts` 会回落到 debug 签名，效果等价于本机 `~/.android/debug.keystore`。
（当前构建机上这两个文件都不存在，走的就是 debug 回落，指纹即上面那把。）

## versionCode 约定（2026-12-04 更正）

**现状：裸值递增。** 0.34 ~ 0.68 全部用这条命令构建：

```powershell
flutter build apk --release --target-platform android-arm64 `
  --build-name=0.xx --build-number=xx
```

`--build-number` 直接就是 versionCode：

| 版本 | versionCode |
| --- | --- |
| 0.66 | 66 |
| 0.67 | 67 |
| 0.68 | 68 |

**不要中途改成 `--split-per-abi`。** 那会给 arm64 加 2000 偏移（68 → 2068），
之后再用裸值就会 `INSTALL_FAILED_VERSION_DOWNGRADE`。要么一直裸值，要么一次性跳过去并永不再回退。

> 本节此前写的是「发布一律用 `--split-per-abi`，arm64 = 2000 + n，例如 `1.2.5+62` → `2062`」，
> 那是 v1.2.x 时代的做法，0.34 起已经改成裸值。照旧文档操作会让 versionCode 平白跳 2000。

## 校验收货

```powershell
# apksigner 需要 JDK，用 Android Studio 自带的那份（flutter 用的也是它）
$env:JAVA_HOME = 'D:\Android Studio\jbr'
$bt = "$env:LOCALAPPDATA\Android\Sdk\build-tools\36.1.0"

# 1. 版本号：应为裸值，与 --build-number 一致
& "$bt\aapt.exe" dump badging YingYue-0.68-arm64.apk | Select-String '^package:'

# 2. 签名指纹：应恒为 34eabaf3…；换机器后会变，届时必须同步更新本文档
& "$bt\apksigner.bat" verify --print-certs YingYue-0.68-arm64.apk | Select-String 'SHA-256 digest'
```

两条都对 = 能覆盖安装线上版本。

## 历史

| 版本 | 证书 SHA-256 | 说明 |
| --- | --- | --- |
| v1.0.0 – v1.1.0 | `ecbc3784…` | 早期构建机的 debug keystore，私钥已丢失 |
| v1.2.0 – v1.2.5 | `d7211935…` | 中间换过一次机器 |
| 0.34 – 0.68（当前） | `34eabaf3…` | 现在的构建机；0.34 之前的个人构建未留档 |

v1.0.x / v1.1.0 的用户在 v1.2.0 时已经历过一次签名变更，只能卸载重装；旧私钥无法从已发布 APK 反推。
