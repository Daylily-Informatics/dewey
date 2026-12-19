"""Fixed Athena statements and ordered parameter values for each UTC refresh slot."""


def statements(slot, account, start, end):
    scope = [f"{slot.hour:02d}", slot.isoformat()]
    window = [start, end, account]
    weights = """
        WITH scope AS (SELECT * FROM dewey_costs.bucket_cache_scope
                WHERE slot=? AND generation=?), roots AS (
            SELECT bucket_name, root, first_day, stop_day FROM scope WHERE kind='prefix'
        ), bucket_totals AS (
            SELECT l.dt, l.bucket_name, l.aws_region, l.storage_class, l.metric_name, sum(l.metric_value) AS total
            FROM dewey_costs.bucket_activity l
            JOIN (SELECT DISTINCT bucket_name FROM roots) s ON s.bucket_name=l.bucket_name
            WHERE l.dt BETWEEN ? AND ? AND l.aws_account_number=?
                  AND l.metric_name IN ('StorageBytes','GetRequests','HeadRequests') AND l.record_type='BUCKET' GROUP BY 1,2,3,4,5
        ), prefix_totals AS (
            SELECT l.dt, l.bucket_name, l.aws_region, l.storage_class, l.metric_name, sum(l.metric_value) AS amount
            FROM dewey_costs.prefix_activity l JOIN roots r
              ON r.bucket_name=l.bucket_name AND r.root=concat(url_decode(l.record_value), '/')
              AND l.dt>=r.first_day AND l.dt<r.stop_day
            WHERE l.dt BETWEEN ? AND ? AND l.aws_account_number=?
                  AND l.metric_name IN ('StorageBytes','GetRequests','HeadRequests') AND l.record_type='PREFIX' AND r.root<>'' GROUP BY 1,2,3,4,5
        ), measured AS (
            SELECT b.dt, b.bucket_name, b.aws_region, b.storage_class, b.metric_name, b.total,
                   CASE WHEN whole.bucket_name IS NOT NULL THEN b.total ELSE p.amount END AS amount
            FROM bucket_totals b
            LEFT JOIN prefix_totals p ON p.dt=b.dt AND p.bucket_name=b.bucket_name AND p.aws_region=b.aws_region
              AND p.storage_class IS NOT DISTINCT FROM b.storage_class AND p.metric_name=b.metric_name
            LEFT JOIN roots whole ON whole.bucket_name=b.bucket_name AND whole.root=''
              AND b.dt>=whole.first_day AND b.dt<whole.stop_day
        ) SELECT * FROM measured WHERE amount>0 AND amount<=total
    """
    cur = """
        WITH scope AS (SELECT * FROM dewey_costs.bucket_cache_scope
                WHERE slot=? AND generation=?)
        SELECT CAST(CAST(c.line_item_usage_start_date AS date) AS varchar) AS day,
               b.bucket_name AS resource, c.line_item_product_code AS service, c.product_region_code AS region,
               c.line_item_usage_type AS usage, c.line_item_operation AS operation, c.product_pricing_unit AS unit,
               c.line_item_currency_code AS currency, c.line_item_line_item_type AS item_type,
               sum(CAST(c.line_item_usage_amount AS decimal(38,12))) AS quantity,
               sum(CAST(c.line_item_unblended_cost AS decimal(38,12))) AS cost
        FROM dayec_cur.cur2_hourly c JOIN (SELECT bucket_name FROM scope WHERE kind='bucket') b
          ON regexp_replace(c.line_item_resource_id, '^arn:aws:s3:::', '')=b.bucket_name
        WHERE c.billing_period BETWEEN ? AND ?
          AND CAST(c.line_item_usage_start_date AS date) BETWEEN CAST(? AS date) AND CAST(? AS date)
          AND c.line_item_usage_account_id=? AND c.line_item_product_code='AmazonS3'
        GROUP BY 1,2,3,4,5,6,7,8,9
    """
    return {
        "weights": (weights, [*scope, *window, *window]),
        "cur": (cur, [*scope, start.strftime("%Y-%m"), end.strftime("%Y-%m"), *window]),
    }
