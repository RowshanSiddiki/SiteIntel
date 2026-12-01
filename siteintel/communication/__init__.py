from flask import Blueprint


communication_bp = Blueprint(
    "communication", __name__, url_prefix="/api/projects/<int:project_id>/communication"
)

from siteintel.communication import routes as routes
