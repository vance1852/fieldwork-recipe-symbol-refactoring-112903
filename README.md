# 育苗规程语言服务的安全改名与兼容交接

fixtures/program.txt 保存源声明或示例规程。fixtures/records.json 保存与之对应的合成工位或业务记录。

## 交换约定

文件 span 采用 Unicode 字符偏移，半开区间。baseRev 是编辑计划所依据的文档版本。installed 中 revision 是部署规程版本，acceptedAliases 是端点已实际接受的名称。

## 读取资料

使用 Python 3.11.2 和标准库。运行 python3 -m unittest -v 核对资料，运行 python3 read_bundle.py 查看规程大小及记录字段。读取入口也接受一个同结构资料目录。manifest.json 保存原始字节的 SHA-256。

## 语言服务与交接工具

实现位于 `nursery_ls/`，只用 Python 3.11 标准库；命令行入口是 `python -m nursery_ls`。

### 规程语言

每个 `module` 是一份独立文档：

```
module 名字 {
    let 名字 = 表达式 ;
    fn 名字(参数, ...) = 表达式 ;
    import 模块.导出 ;
    import 模块.导出 as 本地名 ;
    export let 名字 = 表达式 ;
    export 本地名 ;
    export 本地名 as 公开名 ;
    reexport 模块.导出 as 公开名 ;
    emit 表达式 ;
    when 配置开关 { 语句... }
}
```

解析是容错的：文件正在输入、表达式写到一半时仍会生成与**当前缓冲区**一致的
语法树，并给出 `incomplete` / `unterminated-*` 诊断；位置绝不复用旧版本。

### 改名

`preview_rename` / `apply_rename` 只改**绑定到选中定义**的引用：

* 本地定义（参数、函数、`let`、导入别名）只改其作用域链上的引用；
* 公开定义（`export let`、`export x as y`、`reexport`）改所有指向该公开名的
  引用，跨文件、跨 `when` 配置；`import 模块.名`（无别名）的本地拼写随公开名
  一起改变；
* `export 本地名 as 公开名` 的**公开拼写**与**值的实际定义**分开报告，
  选其中一个不会自动改另一个（`publicSpelling` / `valueDefinition` /
  `publicNameChanged` / `valueDefinitionChanged`）。

编辑计划携带 `baseRev` 与原文快照；应用时逐条核对，任何一条对不上就整体拒绝，
不会按旧偏移改到后面的有效片段。预览基于未保存缓冲区时会标记 `basedOnBuffer`。

改名捕获（`name-capture`）在以下情况报告，并尽量给出可复核的规避编辑
（`avoidances`，先改开冲突绑定再重试）：

* 新名字与同作用域已有绑定撞名；
* 目标引用会被更内层同名绑定遮蔽；
* 原名下指向另一个同名定义的引用会被目标吸走；
* 公开改名会使导入方的本地名与已有绑定撞名。

无法通过透明编辑保住原解释时（例如冲突方是公开绑定），报告
`capture-unavoidable` 并带上模块、位置与受影响配置（`configuration`）。
受影响站点配置在 `affectedConfigurations` 中给出（使用 `records.json` 的
`configurations` 映射到站点）。

### 兼容交接

* `provide_alias(module, old, new)` 生成合格兼容入口（`reexport 模块.new as old`），
  校验它确实指向与旧名相同的值；同名入口被另一个定义占用或有多个同名导出时
  不承诺兼容。
* `compat_report` 分开报告 `entry`（入口是否合格）与 `problems`（是否还能承诺）。
* `retire(module, old, new, receipts)` 只在每个接收端站点都有升级完成凭据
  （`state == confirmed` 且 `acceptedAliases` 含新名称）时允许撤下旧名。
  凭据可以新提交，覆盖同一站点同版本的旧记录。
* `audit(baseline)` 逐站点列出实际用到的导出名称、解析结果与值，无法解析时给出
  确切错误码。
* `unrenamable_reasons(module, offset, new_name)` 汇总无法改名的原因与位置。

### 命令行

```
python -m nursery_ls fixtures query  --module shared --offset 27
python -m nursery_ls fixtures preview --module shared --offset 27 --to sourceTray
python -m nursery_ls fixtures apply  --module shared --offset 27 --to sourceTray --save
python -m nursery_ls fixtures compat --module shared --from tray --to sourceTray
python -m nursery_ls fixtures alias  --module contract --old legacyTray --new trayNew
python -m nursery_ls fixtures retire --module contract --old legacyTray --new trayNew \
    --receipt east:4:confirmed:trayNew --receipt west:4:confirmed:trayNew
python -m nursery_ls fixtures audit  --baseline legacyTray=48
python -m nursery_ls fixtures reasons --module north --offset 87 --to sourceTray
```

所有输出都是 JSON。`--set 模块=文本` 可以在命令行注入未保存缓冲区。

### 测试

```
python3 -m unittest -v
```
