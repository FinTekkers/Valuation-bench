"""Two truth calculations for American option books: QuantLib finite differences
(`engine_ql`) and our own numpy CRR tree (`engine_crr`), on one shared zero curve (`inputs`).
`book.build_book` checks both against QuantLib's anchor table, values a book with each and
writes it only when they agree. Not a template: no scored task is generated from it."""
