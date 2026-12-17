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
m_close_events AS (
    SELECT p.period_label, COUNT(*) AS value
    FROM periods AS p
    JOIN semantic.claim_status_change AS e ON e.effective_date >= p.period_start AND e.effective_date < p.period_end
    JOIN claims AS c ON c.id = e.claim_sk
    WHERE e.status IN ('closed')
    GROUP BY p.period_label
),
m_new_claims AS (
    SELECT p.period_label, COUNT(*) AS value
    FROM periods AS p
    JOIN claims AS c ON c.reported_date >= p.period_start AND c.reported_date < p.period_end
    GROUP BY p.period_label
),
m_reopen_events AS (
    SELECT p.period_label, COUNT(*) AS value
    FROM periods AS p
    JOIN semantic.claim_status_change AS e ON e.effective_date >= p.period_start AND e.effective_date < p.period_end
    JOIN claims AS c ON c.id = e.claim_sk
    WHERE e.status IN ('open') AND e.previous_status IN ('closed')
    GROUP BY p.period_label
),
keys AS (
    SELECT p.period_label FROM periods AS p
)
SELECT TOP (200) p.period_label,
       p.period_start,
       p.period_end,
       COALESCE(m1.value, 0) * 100.0 / NULLIF(COALESCE(m2.value, 0) + COALESCE(m3.value, 0), 0) AS closing_ratio_pct
FROM keys AS k
JOIN periods AS p ON p.period_label = k.period_label
LEFT JOIN m_close_events AS m1 ON m1.period_label = k.period_label
LEFT JOIN m_new_claims AS m2 ON m2.period_label = k.period_label
LEFT JOIN m_reopen_events AS m3 ON m3.period_label = k.period_label
ORDER BY p.period_start;
-- params: ["2024-01-01", "2026-01-01"]
