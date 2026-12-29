# 总览流水线索引维护

v0.1.118 的原始发布包新增了待编码核验计数。旧索引没有覆盖任务进度，积压时可能读取整张任务表。后续版本在数据库迁移时自动替换。已经完成替换的实例无需再操作。

如需在 v0.1.118 在线维护，先确认已有有效备份，在播放空闲时用 Lite 数据库的所有者连接对应的 PostgreSQL 数据库。逐条执行，保持自动提交。不要与升级、还原或其他维护操作并行。

```sql
SELECT to_regclass('public.jobs_dashboard_stages'), to_regclass('public.jobs_dashboard_pipeline');
```

只有第一列为空且第二列为旧索引时才需要新建。

```sql
SET maintenance_work_mem='8MB';
SET max_parallel_maintenance_workers=0;
CREATE INDEX CONCURRENTLY jobs_dashboard_stages ON public.jobs (state,updated_at)
  INCLUDE (archived_at,lease_until,next_run,progress)
  WHERE NOT cancel_requested AND NOT context?'duplicate_of'
    AND context->>'subscription_scope_excluded' IS DISTINCT FROM 'true';
SELECT indisvalid, indisready, pg_get_indexdef(indexrelid)
  FROM pg_index WHERE indexrelid='public.jobs_dashboard_stages'::regclass
  AND indrelid='public.jobs'::regclass;
```

确认上面两个布尔值均为真，索引定义与上文一致，总览统计正确后，才可移除旧索引。若中断或校验失败，保留旧索引，先排查失败原因。

```sql
DROP INDEX CONCURRENTLY IF EXISTS public.jobs_dashboard_pipeline;
```
