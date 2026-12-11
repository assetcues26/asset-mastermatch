# Asset Master Match API — Technical Integration Specification

**Document Purpose:** End-to-end technical integration reference for the Application Engineering team to integrate the **Asset Master Match** service into the existing AssetCues application.

---

## 1. Deployed Environment & Endpoint Details

| Property | Value |
| :--- | :--- |
| **API Endpoint URL** | `https://assetregistry-dev-h2adawftb7e7gtek.centralindia-01.azurewebsites.net/api/asset_master_match` |
| **HTTP Method** | `POST` |
| **Authentication** | `Anonymous` (no API key, Function key, or Bearer token required) |
| **Protocol** | `HTTPS` (`TLS 1.2+`) |
| **Request Content-Type** | `application/json; charset=utf-8` |
| **Response Content-Type** | `application/json` |
| **Azure Function App** | `Assetregistry-dev` (Resource Group: `v6-AI`, Region: `Central India`, Linux Python 3.11) |
| **Vector Index** | Pinecone index `master-data-vectors` (`1536` dimensions) |
| **QA / Test Workbench UI** | `https://assetcues-dev-chatbot-htf4b2era4fpbvd0.centralindia-01.azurewebsites.net/asset-master` |

### CORS Notes
- **Backend-to-Backend Integration (Recommended):** Calling the endpoint from your application backend/API server has no CORS restrictions.
- **Direct Browser / SPA Calls:** Currently allowlisted origins on `Assetregistry-dev` are:
  - `https://assetcues-dev-chatbot-htf4b2era4fpbvd0.centralindia-01.azurewebsites.net`
  - `http://localhost:4173` / `http://127.0.0.1:4173`
  - `https://portal.azure.com`
  - *If the existing web frontend calls this endpoint directly from the browser on a different domain, add that origin to the Function App's CORS configuration first.*

---

## 2. Batching, Concurrency & Timeout Limits

| Parameter | Live Value | Integration Requirement |
| :--- | :--- | :--- |
| **Max Assets per Request** | **`50`** | Sending `> 50` total assets across a request returns `HTTP 400`. Split larger payloads (e.g., 500 or 5,000 staging rows) into chunks of `<= 50` assets per HTTP call. |
| **Server-Side Parallelism** | **`10`** workers | Up to 10 assets inside a batch are processed concurrently per request. |
| **Server Soft Batch Deadline** | **`90` seconds** | At `90s`, the API stops waiting on any remaining in-flight items in the batch, marks only unfinished items with `"Error": true, "Message": "Match timed out"`, and returns all completed items normally in `HTTP 200` (or `503` if all failed). |
| **Azure Host Timeout** | **`240` seconds** | `00:04:00` (`host.json`), ensuring the `90s` graceful batch deadline always wins before Azure terminates the worker. |
| **Recommended Client Timeout** | **`120` seconds** | Configure your HTTP client timeout to **110–120 seconds** (`> 90s`) so the caller never aborts prematurely before receiving the server's structured response. |
| **`AssetName` Max Length** | **`800` chars** | Normalized length `> 800` fails **only that row** (`"Error": true, "Message": "AssetName exceeds maximum length"`). |
| **`AssetDescription` Max Length** | **`800` chars** | Silently truncated internally if longer; never fails the row. |
| **Generated `MakeModel` / `Model` Cap** | **`150` chars** | Any generated `master.MakeModel` or `master.Model` string is guaranteed `<= 150` characters. |
| **Generated `SubCategory` Cap** | **`200` chars** | Any generated `master.SubCategory` string is guaranteed `<= 200` characters. |

---

## 3. Request Payload Specification

The API accepts **two** request envelope formats. Both produce the exact same response format.

### 3.1 Option A — Preferred Envelope (`requests[]`)
Supports one or multiple customers in a single HTTP request (up to 50 total assets across all groups). Each group is strictly isolated by its own `CustomerId` during vector search.

```json
{
  "requests": [
    {
      "CustomerId": 1072,
      "assets": [
        {
          "AssetId": 5001,
          "StagingId": "STG-1001",
          "AssetName": "Apple MacBook Pro 14 M3",
          "AssetDescription": "14-inch laptop, 16GB RAM, 512GB SSD",
          "AssetClass": "Computer Equipment",
          "AssetClassId": 101,
          "Category": "IT Equipment",
          "CategoryId": 205,
          "UOM": "EA",
          "Count": 1,
          "Cost": 165000
        }
      ]
    }
  ]
}
```

### 3.2 Option B — Legacy Flat Envelope (Single Customer)
Supported when all assets in the batch belong to the same `CustomerId`.

```json
{
  "CustomerId": 1072,
  "assets": [
    {
      "AssetId": 5001,
      "StagingId": "STG-1001",
      "AssetName": "Apple MacBook Pro 14 M3"
    }
  ]
}
```

---

### 3.3 Input Fields Reference

#### Envelope-Level Fields
| Field | Type | Required | Description |
| :--- | :--- | :---: | :--- |
| `requests` | `array<object>` | Yes *(Option A)* | Non-empty array of `{ "CustomerId", "assets" }` objects. |
| `CustomerId` | `integer` | **Yes** | Required per group in `requests[]` (Option A) or at root (Option B). Integer-valued strings (e.g. `"1072"`) are accepted and parsed to `int`. Missing/non-integer returns `HTTP 400`. |
| `assets` | `array<object>` | **Yes** | Non-empty array of asset objects (`1..50` total assets per HTTP request). |
| `NewMasterCreationAllowed` | `string` | No | Batch gate, same meaning as per-asset `GenerationConfig`. `"N"` searches master and does not invent make, model, subcategory, or audit. Absent or `"Y"` allows generation. An asset that sets its own flag keeps that value. Echoed on every result as `"Y"` or `"N"`. |

#### Per-Asset Object Fields (`assets[i]`)
| Field | Type | Required | Technical Behavior |
| :--- | :--- | :---: | :--- |
| `AssetName` | `string` | **Yes** | Primary input text (`1..800` chars after whitespace normalization). If missing/blank, only that row returns `"Error": true, "Message": "AssetName is required"`. |
| `AssetId` | `integer \| string \| null` | No | **Pass-through correlation ID (Return-Always).** Sent back verbatim as `"AssetId"` on every response row (`null` if omitted). Zero type coercion or logic. Accepted input aliases: `AssetId`, `AssetID`, `asset_id`, `assetId`. |
| `StagingId` | `integer \| string \| null` | No | **Pass-through correlation ID (Return-Always).** Sent back verbatim as `"StagingId"` on every response row (`null` if omitted). Zero type coercion or logic. Accepted input aliases: `StagingId`, `StagingID`, `staging_id`, `staggingID`, `StaggingId`, `stagging_id`. |
| `AssetDescription` | `string \| null` | No | Optional descriptive text used to enrich vector retrieval and model generation. |
| `AssetClass` | `string \| null` | No | **Strict hierarchy filter (case/punctuation-normalized):** When provided, restricts both search and generation strictly under this `AssetClass` for `CustomerId` (never recommends or generates under another `AssetClass`). |
| `AssetClassId` | `integer \| null` | No | **Strict hierarchy filter:** When non-null, restricts search and generation strictly to `assetclassid == AssetClassId`. |
| `Category` | `string \| null` | No | **Strict hierarchy filter (case/punctuation-normalized):** When provided, restricts search and generation strictly under this `Category`. When omitted while `AssetClass` is provided, search runs strictly across the categories mapped under that `AssetClass`. |
| `CategoryId` | `integer \| null` | No | **Strict hierarchy filter:** When non-null, restricts search and generation strictly to `categoryid == CategoryId`. |
| `SubCategory` | `string \| null` | No | Optional strict filter on `subcategory` when caller wants search locked to a specific subcategory name; echoed back if provided. |
| `SubCategoryId` | `integer \| null` | No | Optional strict filter on `subcategoryid`; echoed back if provided. |
| `UOM` | `string \| null` | No | Optional Unit of Measure (e.g., `"EA"`, `"NOS"`, `"PCS"`, `"KG"`, `"LTR"`, `"MTR"`, `"SQFT"`). Case-insensitive key match (`UOM` / `uom`). Used on `MatchFound == "N"` rows to validate `master.Split`, and echoed back if provided. |
| `AcquisitionDate` | `string \| null` | No | Echoed back as-is on the response row if provided. |
| `AssetNumber` | `string \| null` | No | Echoed back as-is on the response row if provided. |
| `SubNumber` | `integer \| string \| null` | No | Echoed back as-is on the response row if provided. |
| `AssetType` | `string \| null` | No | Echoed back as-is on the response row if provided. |
| `PlantLocation` | `string \| null` | No | Echoed back as-is on the response row if provided. |
| `Cost` | `number \| null` | No | Echoed back as-is on the response row if provided. |
| `Count` | `number \| null` | No | Echoed back as-is on the response row if provided. |
| *`<Any Extra Key>`* | `any` | No | Any additional custom property sent on an input asset (e.g. `InvoiceLineId`, `TempRowNo`) is echoed back untouched on the result object, **except** reserved output keys (`CustomerId`, `master`, `MatchFound`, `MakeModelGenerated`, `ModelGenerated`, `SubCategoryGenerated`, `Message`, `Error`). |

> **Important Note on `AssetId` / `StagingId` Aliases:** If you send `"AssetID": 99` or `"staggingID": "STG-5"`, the response normalizes the key name to canonical `"AssetId": 99` and `"StagingId": "STG-5"` and will **not** emit duplicate `"AssetID"` or `"staggingID"` keys.

---

## 4. Response Payload Specification

### 4.1 Top-Level Response Envelope (`HTTP 200` and `HTTP 503`)

```json
{
  "request_id": "8f3c2a10",
  "results": [
    { ... },
    { ... }
  ]
}
```

| Field | Type | Always Present | Description |
| :--- | :--- | :---: | :--- |
| `request_id` | `string` | Yes | 8-character correlation ID logged in Azure Application Insights / Function logs. Log this in your app for support/debugging. |
| `results` | `array<object>` | Yes *(on 200/503)* | Flat array of asset result objects in the **exact 1:1 order** of the input assets (`requests[0].assets[0..n]`, then `requests[1].assets[0..m]`, etc.). Length always equals total input assets. |

### 4.2 Top-Level Validation Error Envelope (`HTTP 400`)
Returned only when the request envelope itself is invalid (e.g., invalid JSON, missing `CustomerId`, empty `assets[]`, or `> 50` assets).

```json
{
  "request_id": "8f3c2a10",
  "error": "At most 50 assets allowed per request"
}
```

---

### 4.3 Per-Item Fields in `results[i]`

| Field | Type | Always Present | Possible Values / Notes |
| :--- | :--- | :---: | :--- |
| `CustomerId` | `integer` | **Yes** | Customer ID for this specific asset row. |
| `AssetId` | `integer \| string \| null` | **Yes** | Exact value sent on input, or `null` if omitted. |
| `StagingId` | `integer \| string \| null` | **Yes** | Exact value sent on input, or `null` if omitted. |
| *`<Echoed Input Fields>`* | `any` | If sent | `AssetName`, plus any optional/extra fields provided on the input asset. |
| `master` | `object \| null` | **Yes** | Populated `object` on both `MatchFound == "Y"` and `MatchFound == "N"` (generated master). `null` **only** when `Error == true` (or if internal no-match without generation). |
| `MatchFound` | `string` | **Yes** | `"Y"` = matched an existing customer catalog entry.<br>`"N"` = no acceptable catalog entry found (new master details generated, or row errored). |
| `MakeModelGenerated` | `string` | **Yes** | `"Y"` = `master.MakeModel` was generated (`master.MakeModelId` is `null`).<br>`"N"` = `master.MakeModel` came directly from catalog (or row errored). |
| `ModelGenerated` | `string` | **Yes** | `"Y"` = a non-null `master.Model` was generated (`master.ModelId` is `null`).<br>`"N"` = `master.Model` was not generated (came from catalog, is `null` for unbranded/generic item, or row errored). |
| `SubCategoryGenerated` | `string` | **Yes** | `"Y"` = `master.SubCategory` text was generated on a `MatchFound == "N"` row (`master.SubCategoryId` is `null`).<br>`"N"` = not generated. |
| `Message` | `string \| null` | **Yes** | `null` on normal `MatchFound == "Y"` rows; fixed machine-readable status/error string otherwise (see Section 6). |
| `Error` | `boolean` | **Only on error** | Present and set to `true` **only** when this row failed validation, timed out, or hit an upstream service error. **Omitted** on all normal `MatchFound == "Y"` and `MatchFound == "N"` rows. Check `row.Error === true`. |

---

## 5. Outcome Matrix & `master` Object Schema

Every item in `results[]` resolves to **one of 4 deterministic states**. Your integration code should branch on `Error`, `MatchFound`, and `MakeModelGenerated` as shown below:

### Summary Decision Table

| Outcome Scenario | `Error` | `MatchFound` | `MakeModelGenerated` | `ModelGenerated` | `SubCategoryGenerated` | `master` Object | Catalog IDs Present? | FAR Tracking & Split Fields in `master`? |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: |
| **1a. Exact Catalog Match (Make & Model Match)** | *(absent)* | `"Y"` | `"N"` | `"N"` | `"N"` | **10 keys** | Taxonomy IDs + `MakeModelId` (+ `ModelId` if in catalog) | **No** *(omitted)* |
| **1b. Partial Match — Model Generated (Make Matched, Model Missing/Mismatched)** | *(absent)* | `"Y"` | `"N"` | `"Y"` | `"N"` | **10 keys** | Taxonomy IDs + `MakeModelId` kept; `ModelId: null` | **No** *(omitted)* |
| **2. Partial Match — Make & Model Generated (Taxonomy Matched)** | *(absent)* | `"Y"` | `"Y"` | `"Y"` or `"N"` | `"N"` | **10 keys** | Taxonomy IDs present; `MakeModelId: null`, `ModelId: null` | **No** *(omitted)* |
| **3. No Catalog Match (New Master Generated)** | *(absent)* | `"N"` | `"Y"` | `"Y"` or `"N"` | `"Y"` or `"N"` | **14 keys** | Echoed `AssetClassId`/`CategoryId` if sent; `SubCategoryId`, `MakeModelId`, `ModelId` all `null` | **Yes** (`AuditIndicator`, `TrackingMethod`, `AuditMethod`, `Split`) |
| **4. Row Error / Timeout** | `true` | `"N"` | `"N"` | `"N"` | `"N"` | `null` | N/A (`master` is `null`) | N/A |

---

### 5.1 `master` Object Schema when `MatchFound == "Y"` (10 Keys)
Applies to **Outcomes 1a, 1b, and 2**:

| Field inside `master` | Type | Outcome 1a (`MakeModelGenerated == "N"`, `ModelGenerated == "N"`) | Outcome 1b (`MakeModelGenerated == "N"`, `ModelGenerated == "Y"`) | Outcome 2 (`MakeModelGenerated == "Y"`) |
| :--- | :--- | :--- | :--- | :--- |
| `AssetClass` | `string \| null` | From catalog | From catalog | From catalog |
| `AssetClassId` | `integer \| null` | From catalog | From catalog | From catalog |
| `Category` | `string \| null` | From catalog | From catalog | From catalog |
| `CategoryId` | `integer \| null` | From catalog | From catalog | From catalog |
| `SubCategory` | `string \| null` | From catalog | From catalog | From catalog |
| `SubCategoryId` | `integer \| null` | From catalog | From catalog | From catalog |
| `MakeModel` | `string` | Catalog `MakeModel` text | Catalog `MakeModel` text | Generated manufacturer/make (or item name if unbranded) |
| `MakeModelId` | `integer \| null` | Catalog `MakeModelId` (`integer`) | Catalog `MakeModelId` (`integer`) | Always `null` |
| `Model` | `string \| null` | Catalog `Model` text (or `null` if item has no model) | Generated model string (`<= 150` chars, brand stripped) | Generated model string if identifiable, else `null` |
| `ModelId` | `integer \| null` | Catalog `ModelId` (or `null` if item has no model) | Always `null` | Always `null` |

> **Important:** `AuditIndicator`, `TrackingMethod`, `AuditMethod`, and `Split` are **never** present on `MatchFound == "Y"` rows.

---

### 5.2 `master` Object Schema when `MatchFound == "N"` and No Error (14 Keys)
Applies to **Outcome 3 (New Master Generated)**:

| Field inside `master` | Type | Value Guarantee |
| :--- | :--- | :--- |
| `AssetClass` | `string \| null` | Caller's `AssetClass` (or resolved from caller's `AssetClassId` within customer master), else `null`. Never switches to another `AssetClass`. |
| `AssetClassId` | `integer \| null` | Caller's `AssetClassId` (or resolved from customer's matching `AssetClass` in master when unambiguous), else `null`. |
| `Category` | `string \| null` | Caller's `Category`, or when omitted while `AssetClass` was provided, resolved strictly from categories mapped under that `AssetClass` in customer master (else `null`). |
| `CategoryId` | `integer \| null` | Caller's `CategoryId`, or resolved `CategoryId` of the mapped `Category` under caller's `AssetClass` (else `null`). |
| `SubCategory` | `string \| null` | Generated short generic subcategory name (`<= 200` chars) strictly valid under `AssetClass` / `Category`, or `null`. |
| `SubCategoryId` | `null` | Always `null`. |
| `MakeModel` | `string` | Generated manufacturer/brand name (or normalized asset name when unbranded), `<= 150` chars, non-empty. |
| `MakeModelId` | `null` | Always `null`. |
| `Model` | `string \| null` | Generated product model (`<= 150` chars) when distinct from `MakeModel`; `null` for unbranded/generic items. |
| `ModelId` | `null` | Always `null`. |
| `AuditIndicator` | `string` | Indicator code: `"YES"`, `"NO"`, or `"NOTDEFINED"`. |
| `TrackingMethod` | `string \| null` | Non-null **only** when `AuditIndicator == "YES"`; `null` otherwise (see enum table in Section 5.3). |
| `AuditMethod` | `string \| null` | One audit-method **code** when `AuditIndicator == "YES"`; `null` otherwise. Display names are not sent. |
| `Split` | `string` | Strictly `"Y"` or `"N"`. |

---

### 5.3 Enumerations & Invariants for New-Master Fields (`MatchFound == "N"`)

#### `AuditIndicator`, `TrackingMethod`, and `AuditMethod` Pairing Rules
On a new-master row the service assigns this triple from the asset text. `AuditIndicator` and `AuditMethod` are the stable codes. `TrackingMethod` is the master name. A row carries at most one audit method, and that code belongs only to its tracking method.

First match wins: software licence or subscription → `SELF_CERTIFICATION`; salary or service fee → `NOTDEFINED`; consumable or measurable UOM → `NO`; road or yard vehicle → `GPS`; indoor moving machine → `RTLS`; installed plant (split or cassette AC, HVAC, lift, diesel generator, transformer) → `MANUAL`; land or building → `SELF_CERTIFICATION`; rack server, blade server, storage array, SAN switch, or core switch → `BARCODE_RFID`; every other taggable asset, including ovens, fans, chairs, laptops, and desktops → `BARCODE`. `END_MANAGEMENT` is legal and is not assigned.

The stored triple always satisfies these invariants:

1. If `AuditIndicator` is `"NO"` or `"NOTDEFINED"`:
   - `TrackingMethod` is guaranteed `null`
   - `AuditMethod` is guaranteed `null`
2. If `AuditIndicator` is `"YES"`:
   - Both `TrackingMethod` and `AuditMethod` are guaranteed **non-null**, and `AuditMethod` is exactly one code from that tracking method:

| `AuditIndicator` | `TrackingMethod` (Exact String) | Allowed `AuditMethod` code (exactly one) |
| :--- | :--- | :--- |
| `"YES"` | `"Indirect Tracking"` | `"SELF_CERTIFICATION"` |
| `"YES"` | `"Direct Tracking"` | `"MANUAL"` \| `"BARCODE"` \| `"RFID"` \| `"BARCODE_RFID"` |
| `"YES"` | `"Active Tracking"` | `"END_MANAGEMENT"` \| `"GPS"` \| `"RTLS"` |
| `"NO"` | `null` | `null` |
| `"NOTDEFINED"` | `null` | `null` |

#### `Split` Values
- `"Y"` — Discrete/countable asset type that can be split into individual unit records.
- `"N"` — Continuous/measurable quantity (e.g., `KG`, `Litre`, `Meter`, `Sq. Ft`, `TON`, hours) or non-splittable bulk/lot line.

---

## 6. HTTP Status Codes & `Message` Reference

### 6.1 HTTP Status Codes

| HTTP Status | Meaning | Response Body Shape | Recommended Caller Action |
| :---: | :--- | :--- | :--- |
| **`200 OK`** | Batch processed (individual rows inside `results[]` may still have `"Error": true`). | `{ "request_id", "results": [...] }` | Iterate `results[]`; process normal rows and handle any row where `row.Error === true`. |
| **`400 Bad Request`** | Request payload failed structural validation (malformed JSON, missing `CustomerId`, empty `assets[]`, or `> 50` assets). | `{ "request_id", "error": "<reason>" }` | Do **not** retry unchanged payload; fix request structure/chunking. |
| **`503 Service Unavailable`** | **Every** row in the batch failed due to an upstream dependency or batch deadline. | `{ "request_id", "results": [...] }` | Retry with exponential backoff (e.g., 2s, 5s, 10s; max 2–3 retries). |

---

### 6.2 Row-Level `Message` Strings (`results[i].Message`)

| `Message` Value | `Error` Field | `MatchFound` | Meaning | Retryable Row? |
| :--- | :---: | :---: | :--- | :---: |
| `null` | *(absent)* | `"Y"` | Clean catalog match (exact or partial). | No (Success) |
| `"fallback_index"` | *(absent)* | `"Y"` | Matched top-scoring catalog candidate via deterministic fallback. | No (Success) |
| `"No master data candidates found"` | *(absent)* | `"N"` | Customer has no matching vectors in scope; new master fields generated in `master`. | No (Success — New Master) |
| `"No acceptable master match"` | *(absent)* | `"N"` | Candidates were below similarity threshold or rejected; new master fields generated in `master`. | No (Success — New Master) |
| `"AssetName is required"` | `true` | `"N"` | `AssetName` was missing, `null`, or whitespace-only. | No (Fix input data) |
| `"AssetName exceeds maximum length"` | `true` | `"N"` | Normalized `AssetName` exceeded `800` characters. | No (Truncate/fix input) |
| `"Match timed out"` | `true` | `"N"` | Item did not finish within the `90s` batch deadline. | **Yes** |
| `"Gemini rate limit hit"` | `true` | `"N"` | Upstream LLM quota/rate limit (`429`). | **Yes** (with backoff) |
| `"Embedding service unavailable"` | `true` | `"N"` | Upstream embedding endpoint temporarily unavailable (`503`). | **Yes** (with backoff) |
| `"Embedding service error"` | `true` | `"N"` | Upstream embedding call error. | **Yes** |
| `"Failed to embed AssetName"` | `true` | `"N"` | Embedding returned empty vector. | **Yes** |
| `"Master data search unavailable"` | `true` | `"N"` | Pinecone query failed or timed out. | **Yes** |
| `"Gemini selection unavailable"` | `true` | `"N"` | Upstream LLM service temporarily unavailable (`503`). | **Yes** (with backoff) |
| `"Failed to select master match"` | `true` | `"N"` | Upstream LLM generation failed during partial-match fill. | **Yes** |
| `"Match pipeline error"` | `true` | `"N"` | Unexpected unhandled worker error for this item. | **Yes** (log `request_id`) |

---

## 7. Complete End-to-End Request & Response Example

### 7.1 Sample Request (`POST /api/asset_master_match`)

```json
{
  "requests": [
    {
      "CustomerId": 1072,
      "assets": [
        {
          "AssetId": 10001,
          "StagingId": "STG-9001",
          "AssetName": "Dell Latitude 5440 Laptop",
          "AssetDescription": "Intel Core i7 13th Gen, 16GB RAM, 512GB SSD",
          "UOM": "EA",
          "Count": 5
        },
        {
          "AssetId": 10002,
          "StagingId": "STG-9002",
          "AssetName": "Logitech MX Master 3S Wireless Mouse",
          "AssetDescription": "Bluetooth ergonomic mouse",
          "UOM": "NOS",
          "Count": 10
        },
        {
          "AssetId": 10003,
          "StagingId": "STG-9003",
          "AssetName": "Industrial Transformer Oil",
          "AssetDescription": "Bulk insulating oil drum supply",
          "AssetClass": "Consumables",
          "AssetClassId": 410,
          "Category": "Electrical Supplies",
          "CategoryId": 820,
          "UOM": "Litre",
          "Count": 200
        },
        {
          "AssetId": 10004,
          "StagingId": "STG-9004",
          "AssetName": "   "
        }
      ]
    }
  ]
}
```

### 7.2 Sample Response (`HTTP 200 OK`) — Illustrating All 4 Outcomes

```json
{
  "request_id": "4d91e7b2",
  "results": [
    {
      "CustomerId": 1072,
      "AssetId": 10001,
      "StagingId": "STG-9001",
      "AssetName": "Dell Latitude 5440 Laptop",
      "AssetDescription": "Intel Core i7 13th Gen, 16GB RAM, 512GB SSD",
      "Count": 5,
      "UOM": "EA",
      "master": {
        "AssetClass": "Computer Equipment",
        "AssetClassId": 1066,
        "Category": "IT Equipment",
        "CategoryId": 1036,
        "SubCategory": "Laptop",
        "SubCategoryId": 2104,
        "MakeModel": "Dell",
        "MakeModelId": 5512,
        "Model": "Latitude 5440",
        "ModelId": 8830
      },
      "MatchFound": "Y",
      "MakeModelGenerated": "N",
      "ModelGenerated": "N",
      "SubCategoryGenerated": "N",
      "Message": null
    },
    {
      "CustomerId": 1072,
      "AssetId": 10002,
      "StagingId": "STG-9002",
      "AssetName": "Logitech MX Master 3S Wireless Mouse",
      "AssetDescription": "Bluetooth ergonomic mouse",
      "Count": 10,
      "UOM": "NOS",
      "master": {
        "AssetClass": "Computer Equipment",
        "AssetClassId": 1066,
        "Category": "IT Peripherals",
        "CategoryId": 1039,
        "SubCategory": "Mouse",
        "SubCategoryId": 2119,
        "MakeModel": "Logitech",
        "MakeModelId": null,
        "Model": "MX Master 3S",
        "ModelId": null
      },
      "MatchFound": "Y",
      "MakeModelGenerated": "Y",
      "ModelGenerated": "Y",
      "SubCategoryGenerated": "N",
      "Message": null
    },
    {
      "CustomerId": 1072,
      "AssetId": 10003,
      "StagingId": "STG-9003",
      "AssetName": "Industrial Transformer Oil",
      "AssetDescription": "Bulk insulating oil drum supply",
      "AssetClass": "Consumables",
      "AssetClassId": 410,
      "Category": "Electrical Supplies",
      "CategoryId": 820,
      "Count": 200,
      "UOM": "Litre",
      "master": {
        "AssetClass": "Consumables",
        "AssetClassId": 410,
        "Category": "Electrical Supplies",
        "CategoryId": 820,
        "SubCategory": "Insulating Oil",
        "SubCategoryId": null,
        "MakeModel": "Industrial Transformer Oil",
        "MakeModelId": null,
        "Model": null,
        "ModelId": null,
        "AuditIndicator": "NO",
        "TrackingMethod": null,
        "AuditMethod": null,
        "Split": "N"
      },
      "MatchFound": "N",
      "MakeModelGenerated": "Y",
      "ModelGenerated": "N",
      "SubCategoryGenerated": "Y",
      "Message": "No acceptable master match"
    },
    {
      "CustomerId": 1072,
      "AssetId": 10004,
      "StagingId": "STG-9004",
      "AssetName": "   ",
      "master": null,
      "MatchFound": "N",
      "MakeModelGenerated": "N",
      "ModelGenerated": "N",
      "SubCategoryGenerated": "N",
      "Message": "AssetName is required",
      "Error": true
    }
  ]
}
```

---

## 8. Quick Smoke Test (`cURL`)

```bash
curl -X POST "https://assetregistry-dev-h2adawftb7e7gtek.centralindia-01.azurewebsites.net/api/asset_master_match" \
  -H "Content-Type: application/json" \
  --max-time 120 \
  -d '{
    "requests": [
      {
        "CustomerId": 1072,
        "assets": [
          {
            "AssetId": 5001,
            "StagingId": "STG-1001",
            "AssetName": "Apple MacBook Pro 14 M3",
            "AssetDescription": "Apple MacBook Pro 14 M3 Laptop",
            "UOM": "EA"
          }
        ]
      }
    ]
  }'
```

---

## 9. Reference Client Implementation Checklist (Application Team)

1. **Chunking (`<= 50` items/call):** Group staging/asset records into batches of at most **50** assets per HTTP request. You may run multiple batch requests sequentially or with bounded concurrency (e.g., 2–3 concurrent batch requests).
2. **Pass Correlation IDs (`AssetId` / `StagingId`):** Always pass your primary key in `AssetId` and/or `StagingId`. Both keys are guaranteed in every response item (`results[i].AssetId`, `results[i].StagingId`) with exact type preservation, even if a row errors or times out.
3. **Client Timeout (`120s`):** Set HTTP client timeout to `120` seconds so the `90` second server-side batch deadline can return partial completions cleanly instead of throwing a client socket timeout.
4. **Filter Caution (`CategoryId` / `AssetClassId`):** Only send `CategoryId` or `AssetClassId` if the user/workflow explicitly locked them and wants catalog search restricted strictly to those IDs; otherwise omit or send `null` so the service can match across the customer's full catalog.
5. **Row-Level Error Handling:** Always check `if (row.Error === true)` **first** before reading `row.master`:
   - If `row.Error === true`: `row.master` is `null`; inspect `row.Message` (retry only transient errors listed in Section 6.2).
   - If `!row.Error && row.MatchFound === "Y"`: bind existing taxonomy IDs (`AssetClassId`, `CategoryId`, `SubCategoryId`). Check `MakeModelGenerated === "Y"` / `ModelGenerated === "Y"` — when `"Y"`, `MakeModelId` / `ModelId` will be `null` and represent newly suggested text values to create or review.
   - If `!row.Error && row.MatchFound === "N"`: no catalog match existed; `row.master` provides generated `SubCategory`, `MakeModel`, `Model` (with `*Id: null`), plus `AuditIndicator`, `TrackingMethod`, `AuditMethod`, and `Split` for new master creation/review.
6. **Observability:** Persist or log `response.request_id` alongside batch execution logs to trace any request directly in Azure Application Insights (`Assetregistry-dev`).
