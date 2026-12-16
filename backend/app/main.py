"""Starting point of the backend.

This file creates the FastAPI app, connects all the routers (the API endpoints)
and sets up logging. Start the server from the backend folder with:

    uvicorn app.main:app --port 8000
"""
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import (
    abha_profile,
    auth,
    consultations,
    dashboard,
    doctors,
    documents,
    fhir,
    hip,
    hiu,
    hospital,
    network,
    patients,
    portal,
    prescriptions,
    staff,
)

# 1. Create the app
app = FastAPI(title="ABDM Hospital Platform API", version="0.1.0")

# 2. Allow the frontend (which runs on a different address) to call this API
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 3. Add the endpoints. Each file in app/routers/ has its own router,
#    and every URL starts with /api (for example /api/patients).
routers = [
    auth,
    hospital,
    network,
    staff,
    doctors,
    patients,
    abha_profile,
    dashboard,
    consultations,
    prescriptions,
    fhir,
    documents,
    hip,
    hiu,
    portal,
]
for module in routers:
    app.include_router(module.router, prefix="/api")


# 4. Keep patient data out of the server logs.
#    A search like /api/patients?q=9876543210 has a mobile or ABHA number in the URL,
#    so we remove everything after the "?" before uvicorn writes the log line.
class RedactAccessLog(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn gives the access log these values: (client, method, path, http_version, status_code)
        if isinstance(args, tuple) and len(args) >= 3:
            client, method, path, *rest = args
            path_without_query = str(path).split("?", 1)[0]
            record.args = (client, method, path_without_query, *rest)
        return True  # True means "still write the log line"


logging.getLogger("uvicorn.access").addFilter(RedactAccessLog())


# 5. A simple endpoint to check that the server is running
@app.get("/api/health", tags=["system"])
def health():
    return {"status": "ok"}
