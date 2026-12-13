# 0023. L4 sees every eligible path that fits, and a ranked slice past that

Accepted · 2026-12-13

**Decision.** The profile slice L4 gets for an entity (`dma.agent.mapping.slice_paths`) is built in three steps:

1. **Hinted paths**, always, whatever their number: L4 cannot map a column from a path it is not shown.
2. **Every other eligible path**, in contract order, when they fit beside the hints in `PROFILE_SLICE_BUDGET` (120 profile lines). A path is eligible as before: a leaf (not a struct or array) the entity's rows can read (root-readable, or under the entity's own explode), whose type can become one of the entity's column types.
3. **A ranked selection**, when they do not fit. Each path gets a relevance per column. Names are split into lower-cased words on separators, case changes and digits, and common stop words (`the`, `of`, `value`, `record` and the like) are dropped. The name match is 1 when the column's name equals the path's last key once case and separators are dropped; otherwise it is the Jaccard similarity of their words (shared words over all words in either), taken against the last key or against all of the path's keys, whichever is higher. Added to it: 0.5 times the share of the path's words that the column's description also uses; 0.25 when the path has the same parent as one of the column's hints; and 0.2 when the path's type equals the column's, or 0.1 when a numeric path (`tinyint` to `double`) feeds a numeric or `decimal` column. Each column in turn then takes its next best path until every column has `PER_COLUMN_CANDIDATES` (3), and the best paths overall fill the rest of the budget. Ties break by depth (shallower first), then by the path's display form, never by contract position. The chosen paths are shown in contract order.

The ranking reads only the frozen entity (column names, types, descriptions, hints) and the contract. It never reads reference mappings or golden records, so the evaluation measures L4, not the labels.

**Why.** The slice used to be capped at 40 paths: hints first, then eligible paths in contract order. A source with many nested attributes listed before its root fields filled the cap with them. In fixed-target evaluation the reference design has no hints, so on the Yelp sample the 38 `attributes.*` paths took the cap and L4 was never shown name, city, state, postal code, coordinates, stars, review count or is_open (9 of 20 labels). Those columns came back `unsupported`, which measured the cap rather than L4.

A budget instead of a cap keeps every eligible path on today's sources (58 contract paths on the Yelp sample; about 11.5k characters of profile lines per entity). The ranking only matters past it, where it puts each column's most likely sources in front of L4 instead of whichever came first.

**Evaluation.** The fixed-target evaluation reports candidate coverage as its own metric (`fixed_target.candidate_coverage`: of the labels whose source paths the source contract holds, those in L4's slice, recomputed with the same `slice_paths`). Its note gives each entity's slice size out of its candidate paths, says whether all were shown or a ranked selection, names the labels left out, and names apart the labels left out of the count because the contract lacks their paths. The agent's mapping metric carries L4's token use.

**Costs.** A larger slice is a larger L4 prompt: on the Yelp sample about 56 profile lines per entity instead of 40. The budget bounds it. The ranking is a heuristic with fixed weights, set before any result and not tuned to the suite; it can still miss a source whose name shares nothing with its column and whose description does not name it.
