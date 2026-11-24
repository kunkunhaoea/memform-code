# Free-form P4 large-history v1

134 families per N; sizes=[9, 50, 100, 500, 1000]; seed=42.

Derived stress data, not an official MemForm long-history release. Original free-form tasks/signatures, core records, selected S and batch prompt are unchanged. Background id/text and full-pool order reuse the frozen MCQ histories exactly; no resampling, LLM generation or outcome filtering. N9 is an exact object snapshot. Both full_pool order aliases cover all records in new expanded data. Lexical screening is inherited, not independent semantic certification.

The existing dataset runner accepts --cases N1000/cases.jsonl --sample-size 0 --guards B4 A4 A5. No generation is needed during experiments. selected_cases_16/32.json follow the new shared-family pilot order, not the old MCQ development16/32.

Regenerate/verify: python -B scripts/build_freeform_large_history.py [--verify-only]. Identical configuration is verified without writes; differing/corrupt bundles refuse overwrite.
