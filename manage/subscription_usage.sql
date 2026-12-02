WITH audit AS (
    SELECT l."startTime" AS started, l.request_id, l.status,
           COALESCE(NULLIF(l.metadata->>'user_api_key_alias', ''), k.key_alias) AS alias,
           l.metadata#>>'{error_information,error_code}' AS code,
           CASE WHEN l.total_tokens > 0 THEN l.prompt_tokens END AS input_tokens,
           CASE WHEN l.total_tokens > 0 THEN l.completion_tokens END AS output_tokens,
           CASE WHEN l.total_tokens > 0 THEN
               COALESCE(l.metadata#>>'{usage_object,prompt_tokens_details,cached_tokens}',
                        l.metadata#>>'{usage_object,input_tokens_details,cached_tokens}',
                        l.metadata#>>'{additional_usage_values,prompt_tokens_details,cached_tokens}',
                        l.metadata#>>'{additional_usage_values,cache_read_input_tokens}',
                        l.metadata->>'cache_read_input_tokens')
           END AS cached
    FROM public."LiteLLM_SpendLogs" l
    LEFT JOIN public."LiteLLM_VerificationToken" k ON k.token = l.api_key
    WHERE l."startTime" >= %(week)s AND l."startTime" < %(end)s
      AND (left(l.model_id, 24) = 'subscription-owner-4002-'
           OR left(l.model_group, 19) = 'codex_subscription-' OR left(l.model, 19) = 'codex_subscription-')
), buckets AS (
    SELECT period, request_id, status, code, input_tokens, output_tokens,
           CASE WHEN cached ~ '^[0-9]{1,10}$' THEN cached::bigint END AS cache_tokens,
           CASE alias WHEN 'lbw-key' THEN 'lbw' WHEN 'djq-key' THEN 'djq'
                      WHEN 'wyl-key' THEN 'wyl' ELSE 'other' END AS label
    FROM audit JOIN (VALUES ('hour', %(hour)s), ('today', %(today)s), ('week', %(week)s)) p(period, since)
                    ON started >= since
)
SELECT period, COALESCE(label, 'all'), count(DISTINCT request_id), count(*),
       count(*) FILTER (WHERE status='success'), count(*) FILTER (WHERE status='failure'),
       count(*) FILTER (WHERE status='failure' AND code='server_is_overloaded'),
       count(*) FILTER (WHERE status='failure' AND COALESCE(code,'') NOT IN
                        ('server_is_overloaded','upstream_read_error','upstream_decode_error','upstream_cancelled',
                         'upstream_premature_eof','context_length_exceeded','rate_limit_exceeded')),
       sum(input_tokens), count(input_tokens), sum(output_tokens), count(output_tokens),
       sum(cache_tokens)::bigint, count(cache_tokens)
FROM buckets GROUP BY GROUPING SETS ((period, label), (period))
