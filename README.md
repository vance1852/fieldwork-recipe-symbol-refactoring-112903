# 育苗规程语言服务的安全改名与兼容交接

fixtures/program.txt 保存源声明或示例规程。fixtures/records.json 保存与之对应的合成工位或业务记录。

## 交换约定

文件 span 采用 Unicode 字符偏移，半开区间。baseRev 是编辑计划所依据的文档版本。installed 中 revision 是部署规程版本，acceptedAliases 是端点已实际接受的名称。

## 读取资料

使用 Python 3.11.2 和标准库。运行 python3 -m unittest -v 核对资料，运行 python3 read_bundle.py 查看规程大小及记录字段。读取入口也接受一个同结构资料目录。manifest.json 保存原始字节的 SHA-256。
