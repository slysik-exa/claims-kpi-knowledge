WITH periods AS (
    SELECT CAST(? AS varchar(24)) AS period_label, CAST(? AS date) AS period_start, CAST(? AS date) AS period_end
),
claims AS (
    SELECT f.claim_sk AS id, f.reported_date AS reported_date
    FROM semantic.fact_claim AS f
),
m_days_to_close AS (
    SELECT DISTINCT p.period_label,
        PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY DATEDIFF(day, c.reported_date, e.effective_date))
            OVER (PARTITION BY p.period_label) AS value
    FROM periods AS p
    JOIN semantic.claim_status_change AS e ON e.effective_date >= p.period_start AND e.effective_date < p.period_end
    JOIN claims AS c ON c.id = e.claim_sk
    WHERE e.status IN ('closed')
),
keys AS (
    SELECT p.period_label FROM periods AS p
)
SELECT TOP (200) p.period_label,
       p.period_start,
       p.period_end,
       m1.value AS days_to_close_upper_percentile
FROM keys AS k
JOIN periods AS p ON p.period_label = k.period_label
LEFT JOIN m_days_to_close AS m1 ON m1.period_label = k.period_label
ORDER BY p.period_start;
-- params: ["2025-07-01 to 2025-10-01", "2025-07-01", "2025-10-01"]
