# 小忆 RAG 前端

Vue 3 + TypeScript + Vite。页面包括登录、知识库、对话、评测和管理端。

## 开发

```bash
npm install
npm run dev
```

默认地址 `http://localhost:5173`。开发态代理把 `/api` 转发到
`http://localhost:8080`，可用 `VITE_PROXY_TARGET` 覆盖。

默认开启 MSW mock，因此不启动后端也能走完整交互。连接真实后端时在
`.env.local` 设置：

```dotenv
VITE_USE_MOCK=false
VITE_API_BASE=/api/v1
```

## 常用命令

| 命令 | 作用 |
|---|---|
| `npm run dev` | 开发服务器 |
| `npm run build` | 类型检查 + 生产构建 |
| `npm run test` | Vitest |
| `npm run typecheck` | `vue-tsc --noEmit` |
| `npm run lint` | ESLint |
| `npm run gen:api` | 从 `contracts/api/openapi-public.yaml` 生成类型 |
| `npm run check:contract` | 检查手写视图类型与生成契约是否漂移 |

## 目录

```
src/
  api/          axios 实例、SSE 解析、DTO 归一化、接口模块
  app/          布局、路由与守卫
  features/     auth / chat / knowledge / eval / admin
  mocks/        MSW handlers 与种子数据
  stores/       Pinia 全局状态
  styles/       设计令牌与基础样式
  types/        契约生成类型 + 手写视图类型
  utils/        Markdown、时间、CSV、文本工具
test/            Vitest 单测与页面集成测试
```

## 约束

- 只有 `src/api/http.ts` 直接 import axios。
- 渲染层不使用 `v-html`，Markdown 先解析成节点树再组件递归渲染。
- 服务端数据放在 composable 局部状态；Pinia 只保存跨页面状态。
- `/api/v1` 之外的内部路径不进入前端。
