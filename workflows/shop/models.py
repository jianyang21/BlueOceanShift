"""What the LLM fills from a shop-floor message: a stock question, or a sale being reported."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Kind = Literal["item_stock", "low_stock", "out_of_stock", "overview", "price", "list_items", "set_price",
               "record_sale"]


class SaleLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item: str = Field(description="The item as written, e.g. 'hamam soap'")
    qty: Optional[float] = Field(None, description="Quantity as written; null if not said")
    size: Optional[str] = Field(None, description="Pack size or measure as written, e.g. '1 liter', '500g', '2 kg'; "
                                                  "null if not said")
    amount: Optional[float] = Field(None, description="Rupees for this line only if the message says so")


class ShopMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Optional[Kind] = Field(
        None, description="item_stock = how much of an item is left; low_stock = what is running low; "
                          "out_of_stock = what has run out; overview = inventory summary/details; "
                          "price = an item's price; list_items = list the items/products (with prices or stock); "
                          "set_price = change an item's selling price; record_sale = the user is TELLING us a sale happened. "
                          "Null if none of these.")
    item: Optional[str] = Field(None, description="For item_stock/price/set_price: the item as written; for "
                                                  "list_items: a word to filter by, only if said")
    new_price: Optional[float] = Field(None, description="For set_price: the new selling price in rupees, as written")
    page: Optional[int] = Field(None, description="For list_items: the page asked for ('page 2'); null otherwise")
    lines: list[SaleLine] = Field(default_factory=list, description="For record_sale: what was bought")
    customer: Optional[str] = Field(None, description="For record_sale: who bought, as written; null if not said")
    total: Optional[float] = Field(None, description="For record_sale: total rupees if said")
    payment: Optional[Literal["cash", "upi", "card", "khata"]] = Field(
        None, description="For record_sale: cash, upi (GPay/Paytm/PhonePe), card, or khata (on credit); null if not said")
    clarification: Optional[str] = Field(None, description="One short question if something needed is missing")
