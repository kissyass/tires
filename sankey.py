from __future__ import annotations

import os
from typing import Dict, List, Optional, Tuple

import pandas as pd
import plotly.graph_objects as go
from fastapi import status

from tiresem.fastapi_app.models import UploadFileResponseModel
from tiresem.fastapi_app.services.drive import DriveService
from tiresem.fastapi_app.utils import Utils


def get_sankey_service() -> "SankeyService":
    # Wire your DriveService here as you already do in your project.
    return SankeyService(drive_service=DriveService())


class SankeyService:
    """
    Build Plotly Sankey diagrams from a CSV stored in Drive.
    Supports a 'custom' mode with arbitrary chains like 'a->b->c' (multiple allowed).
    """

    def __init__(self, drive_service: Optional[DriveService] = None) -> None:
        self.drive_service = drive_service

    # --------------------------- Public API ---------------------------

    def get_custom_sankey_visualizations(
        self,
        path: str,
        branches: List[str],
        sort_by: str = "count",
        page_size: int = 20,
    ) -> List[go.Figure]:
        """
        Build one or more Sankey figures from `branches`.

        Pagination: first-hop roots across all branches (union of values in the
        first column of each branch). Use `page_size = -1` to disable pagination.

        sort_by:
            - "count": link value = row count
            - "volume": link value = sum(Volume)
            - "kd": link value = sum(Keyword Difficulty)
        """
        if not self.drive_service:
            raise ValueError("DriveService is not configured.")

        content = self.drive_service.download_file(path)
        df = pd.read_csv(content)
        df = self._ensure_metrics(df)

        parsed = self._parse_branches(branches)
        if not parsed:
            raise ValueError("No valid branches provided. Each must contain at least two columns separated by '->'.")

        # Explode all involved columns (if list-like) before value-level filtering.
        involved_cols = sorted({c for chain in parsed for c in chain})
        for col in involved_cols:
            df = self._explode_if_list(df, col)

        # Build first-hop roots
        roots = self._collect_first_hop_roots(df, parsed)
        if not roots:
            raise ValueError("No first-hop sources found to paginate by. Check the first columns in your branches.")

        # Pages
        if page_size == -1 or page_size is None:
            pages = [roots]
        else:
            pages = [roots[i:i + page_size] for i in range(0, len(roots), page_size)]

        figures: List[go.Figure] = []
        metric_col = {"volume": "Volume", "kd": "Keyword Difficulty"}.get(sort_by)

        for page_idx, page_roots in enumerate(pages, start=1):
            # Filter rows where any (col == value) for this page’s roots
            mask = None
            for col, val in page_roots:
                if col in df.columns:
                    m = (df[col].astype(str) == str(val))
                    mask = m if mask is None else (mask | m)
            if mask is None:
                continue
            df_page = df[mask]
            if df_page.empty:
                continue

            # Build edges from each chain
            edge_frames: List[pd.DataFrame] = []
            for chain in parsed:
                for i in range(len(chain) - 1):
                    src_col, tgt_col = chain[i], chain[i + 1]
                    if src_col not in df_page.columns or tgt_col not in df_page.columns:
                        continue
                    df_link = df_page.dropna(subset=[src_col, tgt_col])
                    if df_link.empty:
                        continue

                    if sort_by == "count":
                        grp = df_link.groupby([src_col, tgt_col]).size()
                    else:
                        grp = df_link.groupby([src_col, tgt_col])[metric_col].sum()

                    grp = grp.reset_index(name="value").rename(
                        columns={src_col: "source", tgt_col: "target"}
                    )
                    edge_frames.append(grp)

            if not edge_frames:
                continue

            # Merge duplicate edges
            all_edges = pd.concat(edge_frames, ignore_index=True)
            all_edges = all_edges.groupby(["source", "target"], as_index=False)["value"].sum()

            # Labels and indices
            labels = list(pd.unique(
                pd.concat([all_edges["source"].astype(str), all_edges["target"].astype(str)])
            ))
            label_index: Dict[str, int] = {label: idx for idx, label in enumerate(labels)}
            src_idx = [label_index[str(s)] for s in all_edges["source"]]
            tgt_idx = [label_index[str(t)] for t in all_edges["target"]]
            vals = all_edges["value"].tolist()

            title = f"Custom Sankey — Page {page_idx}/{len(pages)} (first-hop roots: {len(page_roots)})"
            fig = self._build_sankey_figure(labels, src_idx, tgt_idx, vals, title=title)
            figures.append(fig)

        if not figures:
            raise ValueError("No figures could be built. Check input data and branches.")
        return figures

    def save_figures(
        self,
        folder_path: str,
        figures: List[go.Figure],
    ) -> List[UploadFileResponseModel]:
        """
        Convert each figure to HTML, upload via DriveService, and return metadata.
        """
        if not self.drive_service:
            raise ValueError("DriveService is not configured.")

        results: List[UploadFileResponseModel] = []
        for i, fig in enumerate(figures):
            html_bytes = Utils.get_buf_figure_html(fig)
            fname = f"sankey_{i}.html"
            target = os.path.join(folder_path, fname)
            meta = self.drive_service.upload_file(html_bytes, "text/html", target)

            results.append(UploadFileResponseModel(
                status_code=status.HTTP_201_CREATED,
                detail="Sankey uploaded",
                file_id=meta["id"],
                file_name=target,
                mime_type=meta["mimeType"],
                size=meta["size"],
                created_time=meta["createdTime"],
            ))
        return results

    # ---------------------------- Helpers -----------------------------

    @staticmethod
    def _parse_branches(branches: List[str]) -> List[List[str]]:
        """Convert ['a->b->c', 'x->y'] -> [['a','b','c'], ['x','y']] (ignore 1-node fragments)."""
        out: List[List[str]] = []
        for b in branches:
            cols = [c.strip() for c in b.split("->") if c.strip()]
            if len(cols) >= 2:
                out.append(cols)
        return out

    @staticmethod
    def _ensure_metrics(df: pd.DataFrame) -> pd.DataFrame:
        """Fill NAs in known metric columns if present."""
        if "Volume" in df.columns:
            df["Volume"] = df["Volume"].fillna(0)
        if "Keyword Difficulty" in df.columns:
            df["Keyword Difficulty"] = df["Keyword Difficulty"].fillna(0)
        return df

    @staticmethod
    def _explode_if_list(df: pd.DataFrame, col: str) -> pd.DataFrame:
        """
        Literal-eval and explode a column if it's a serialized list or list-like.
        No-op if the column is missing.
        """
        if col not in df.columns:
            return df
        df[col] = df[col].apply(Utils.custom_literal_eval)
        if df[col].apply(lambda x: isinstance(x, list)).any():
            df = df.explode(col)
        return df

    @staticmethod
    def _build_sankey_figure(
        labels: List[str],
        src_idx: List[int],
        tgt_idx: List[int],
        vals: List[float],
        title: str,
        min_height: int = 600,
        label_factor: int = 18,
        max_height: int = 2000,
    ) -> go.Figure:
        """Create a Plotly Sankey figure with reasonable auto-height."""
        est_height = max(min_height, min(max_height, len(labels) * label_factor))
        fig = go.Figure(go.Sankey(
            arrangement="snap",
            node=dict(label=[str(l) for l in labels], pad=15, thickness=15),
            link=dict(source=src_idx, target=tgt_idx, value=vals),
        ))
        fig.update_layout(title_text=title, font_size=10, height=est_height)
        return fig

    @staticmethod
    def _collect_first_hop_roots(
        df: pd.DataFrame,
        parsed_branches: List[List[str]],
    ) -> List[Tuple[str, str]]:
        """
        For each branch, take the first column and collect unique non-null values.
        Returns a list of (col, value) pairs, deduplicated across branches.
        """
        seen: set[Tuple[str, str]] = set()
        out: List[Tuple[str, str]] = []
        for chain in parsed_branches:
            first_col = chain[0]
            if first_col not in df.columns:
                continue
            vals = df[first_col].dropna().astype(str).unique().tolist()
            for v in vals:
                key = (first_col, v)
                if key not in seen:
                    seen.add(key)
                    out.append(key)
        return out
