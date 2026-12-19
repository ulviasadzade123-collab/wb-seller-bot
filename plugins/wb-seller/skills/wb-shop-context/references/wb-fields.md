# WB report fields (finance API «детализация отчёта о реализации»)

| Field | Meaning |
|---|---|
| sellerOperName | Продажа / Возврат / Доставка / Хранение / Обработка товара / Коррекция продаж / Коррекция возвратов / Штраф … |
| quantity | Units in the row |
| retailPrice | Price before seller discount |
| retailPriceWithDisc | Seller price after seller discount (base for commission) |
| retailAmount | What WB sold for (buyer paid, after СПП) — УСН base |
| spp | СПП % (WB's own discount to the buyer) |
| commissionPercent | Effective commission % applied to retailPriceWithDisc |
| kvwBase / kvw | Base commission % / commission % after СПП (can be negative) |
| ppvzSalesCommission | Commission minus СПП, without VAT (often ≈0 or negative) |
| acquiringFee / acquiringPercent | Payment processing |
| forPay | Paid to seller for the row |
| deliveryService | Logistics cost of a «Доставка» row |
| deliveryMethod | "FBS, …" / "FBW, (МГТ, короба)" |
| bonusTypeName | For logistics: «От клиента …», «К продавцу …» = reverse logistics |
| warehouseLogisticsCoeff | Warehouse logistics coefficient (×1.0 base) |
| paidStorage / paidAcceptance / rebillLogisticCost | Storage / acceptance / relocation |
| penalty / deduction / additionalPayment | Penalties / deductions / extra payments |
| createDate | Report row date — WB filters the period by it |
| saleDt / orderDt | Sale / order date |

Statistics API: orders (`warehouseType` «Склад продавца» = FBS, `oblastOkrugName` = buyer district,
`isCancel`), sales (`saleID` starting with «R» = return). Stock: warehouse_remains report + FBS stock by barcode.
