WITH periods AS (
    SELECT CAST(d.year AS varchar(4)) AS period_label, MIN(d.full_date) AS period_start, DATEADD(day, 1, MAX(d.full_date)) AS period_end
    FROM semantic.dim_date AS d
    WHERE d.full_date >= ? AND d.full_date < ?
    GROUP BY CAST(d.year AS varchar(4))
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
-- params: ["2024-01-01", "2026-01-01"]
