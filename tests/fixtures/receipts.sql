CREATE TABLE product (
    pr_product_key INTEGER PRIMARY KEY, pr_brand VARCHAR, pr_valid_from DATE,
    pr_list_price DECIMAL(12,2), pr_code VARCHAR, pr_valid_to DATE
);
INSERT INTO product
SELECT product_index + 10000,
    CASE WHEN (product_index + product_index // 60) % 60 <> 0
         THEN 'brand-' || ((product_index + product_index // 60) % 60) END,
    CASE WHEN product_index < 60 THEN DATE '1997-01-01' ELSE DATE '1998-07-01' END,
    10 + product_index * 0.15, 'sku-' || (product_index % 60),
    CASE WHEN product_index < 60 THEN DATE '1998-07-01' END
FROM range(120) AS products(product_index);

CREATE TABLE calendar (cl_calendar_key INTEGER PRIMARY KEY, cl_day DATE, cl_year INTEGER);
INSERT INTO calendar
SELECT day_index + 20000, calendar_date, year(calendar_date)
FROM (
    SELECT day_index, DATE '1997-01-01' + day_index::INTEGER AS calendar_date
    FROM range(3653) AS days(day_index)
);

CREATE TABLE receipts (
    rc_order_no INTEGER, rc_product_key INTEGER, rc_sold_calendar_key INTEGER,
    amount DECIMAL(12,2), booking_year INTEGER, PRIMARY KEY (rc_order_no, rc_product_key)
);
INSERT INTO receipts
SELECT 30000 + line_index // 2,
    10000 + line_index % 60
        + CASE WHEN DATE '1997-01-01' + (line_index // 2)::INTEGER >= DATE '1998-07-01'
               THEN 60 ELSE 0 END,
    20000 + line_index // 2,
    1 + (line_index % 127) * 0.13, year(DATE '1997-01-01' + (line_index // 2)::INTEGER)
FROM range(2400) AS lines(line_index);
