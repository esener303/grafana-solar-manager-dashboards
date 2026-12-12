-- High/low tariff window as configured in Solar Manager (Mon-Fri 07-20, Sat 07-13 = high; else low)
CREATE OR REPLACE FUNCTION tariff_period(ts timestamptz) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN extract(isodow FROM ts AT TIME ZONE 'Europe/Zurich') BETWEEN 1 AND 5
         AND extract(hour FROM ts AT TIME ZONE 'Europe/Zurich') BETWEEN 7 AND 19 THEN 'high'
    WHEN extract(isodow FROM ts AT TIME ZONE 'Europe/Zurich') = 6
         AND extract(hour FROM ts AT TIME ZONE 'Europe/Zurich') BETWEEN 7 AND 12 THEN 'high'
    ELSE 'low' END
$$;
GRANT EXECUTE ON FUNCTION tariff_period(timestamptz) TO grafana;
