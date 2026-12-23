# 扩展函数 Manifest

最小单函数 manifest：

```json
{
  "schema_version": 1,
  "name": "double",
  "module": "double_plugin.py",
  "callable": "double",
  "entrypoint": "double_plugin.py:double",
  "parameters": [{"name": "value", "type": "number"}],
  "returns": {"type": "number"},
  "whitelisted": true
}
```

也支持 `functions` 数组声明多个函数。没有 `whitelisted: true` 的声明不会进入注册表。支持类型：`number`、`integer`、`float`、`string`、`boolean`、`array`、`object`、`null`、`any`，以及 `number|string` 或 `oneOf`。返回值还必须可 JSON 序列化。

加载器通过文件路径动态加载同目录插件文件，核心包不导入插件模块。
