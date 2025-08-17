import os
import logging
from typing import Annotated, List, Dict, Optional, Literal
import tempfile
import shutil
from enum import Enum
from fastapi.responses import FileResponse
import datetime

from fastapi import (
    APIRouter,
    HTTPException,
    Depends,
    status,
    Query,
    Path,
    Form
)
from fastapi.responses import StreamingResponse
from tiresem.fastapi_app.models import (
    UploadFilesResponseModel,
    UniqueValuesResponse,
    FilterRequest,
    MostPopularPatternResponseModel,
    MostPopularPatternRequest,
    StatsAndKeywordsResponseModel,
    UploadFilesListModel
)
from tiresem.fastapi_app.dependencies import (
    get_aggregation_service,
    get_separation_service,
    get_treemap_service,
    get_filter_service,
    get_sankey_service
)


router = APIRouter()
logger = logging.getLogger(__name__)

@router.post(
    "/sankey/custom",
    response_model=UploadFilesListModel,
    status_code=status.HTTP_201_CREATED,
    tags=["Sankey"],
    summary="Create Sankey visualization(s) from custom branches",
)
async def build_sankey_custom(
    path_in_drive: str = Query(
        "visualization/",
        description="Drive path of the CSV, e.g. 'visualization/tires.csv'",
    ),
    branches: List[str] = Query(
        ...,  # required
        description=(
            "Branches like 'tire_brands->tire_models->sizes'. "
            "Repeat the param to add multiple branches."
        ),
        alias="branches",
    ),
    sort_by: Literal["count", "volume", "kd"] = Query(
        "count",
        description="Link weighting metric: count = #rows, volume = sum(Volume), kd = sum(Keyword Difficulty)",
    ),
    page_size: int = Query(
        20,
        ge=-1,
        le=100,
        description="Paginate by first-hop roots across all branches (-1 = single page with all).",
    ),
    sankey_svc = Depends(get_sankey_service),
) -> UploadFilesListModel:
    """
    Build and upload Sankey visualization(s) using arbitrary chains of columns.

    - `branches` examples:
        - tire_brands->tire_models->sizes
        - car_make->car_models->sizes
        - tire_types->special_use
    - Pagination: first-hop roots (the first column of each branch). Use `page_size=-1` to disable.
    - Files are uploaded under `/Sankeys/custom_{YYYYMMDD_HHMMSS}/sankey_*.html`.
    """
    if not branches:
        raise HTTPException(
            status_code=422,
            detail="Provide at least one 'branches' parameter, e.g. branches=tire_brands->tire_models->sizes",
        )

    figures = sankey_svc.get_custom_sankey_visualizations(
        path=path_in_drive,
        branches=branches,
        sort_by=sort_by,
        page_size=page_size,
    )

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    uploads = sankey_svc.save_figures(
        folder_path=f"/Sankeys/custom_{timestamp}",
        figures=figures,
    )
    return UploadFilesListModel(files=uploads)
