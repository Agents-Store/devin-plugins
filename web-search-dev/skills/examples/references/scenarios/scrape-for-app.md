# Scenario: Scrape Product Data for an App

You're building an e-commerce app and need to import product data from a competitor's website.

## Step 1: Discover Product URLs

```
Tool: firecrawl_map
Input: {
  "url": "https://store.example.com",
  "limit": 200,
  "search": "product"
}
```

Result: List of product page URLs.

## Step 2: Filter Relevant URLs

From the mapped URLs, select only product pages (e.g., those matching `/products/` or `/shop/`).

## Step 3: Extract Structured Product Data

`firecrawl_scrape` has no `json` format. Product pages of one store share their markup, so work out CSS selectors on one page (`formats: ["rawHtml"]`), then run the `parse` format on each selected URL:

```
Tool: firecrawl_scrape
Input: {
  "url": "https://store.example.com/products/item-1",
  "formats": ["parse"],
  "onlyMainContent": true,
  "parseOptions": { "rules": {
    "name": "h1",
    "price": ".price",
    "description": ".description",
    "category": ".breadcrumb li:last-child",
    "images": { "selector": ".gallery img", "type": "list", "output": "@src" }
  } }
}
```

The fields come back in `parsed`, as strings: convert `price` to a number before importing. Add `waitFor` if the store renders products on the client.

## Step 4: Transform and Import

Use the extracted JSON to create records in your database:

```typescript
// Example: Import to your API
for (const product of extractedProducts) {
  await fetch('/api/products', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      title: product.name,
      price: product.price,
      body_html: product.description,
      images: product.images.map(url => ({ src: url })),
    }),
  });
}
```

## Alternative: Read + Manual Extraction

If the selectors do not match cleanly or the pages differ from each other:

```
Tool: read_url
Input: { "url": ["<up to 5 product URLs>"] }
```

Then parse the markdown output to extract product data using code.

## Tips

- Process in batches of 10-20 products to stay within rate limits
- Save raw scraped data before transforming — useful for debugging
- Add delays between batch requests (1-2 seconds)
- Verify extracted data quality on first few items before bulk import
