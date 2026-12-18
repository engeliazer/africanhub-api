from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity
from sqlalchemy.orm import joinedload
from database.db_connector import get_db
from auth.models.models import User
from applications.models.models import Application, ApplicationDetail, ApplicationStatus
from subjects.models.models import Subject, Topic, SubTopic, Season, SeasonSubject, Course, CourseSubject
from subjects.models.schemas import (
    SubjectCreate, SubjectUpdate, SubjectInDB,
    TopicCreate, TopicUpdate, TopicInDB,
    SubTopicCreate, SubTopicUpdate, SubTopicInDB,
    SeasonCreate, SeasonInDB, SeasonSubjectCreate,
    subject_to_dict,
    subject_badge_fields,
)
from subjects.controllers.document_utils import (
    parse_subject_create_payload,
    parse_subject_update_payload,
    get_details_document_file,
    handle_subject_details_document_upload,
    delete_subject_details_document,
    replace_subject_details_document,
    should_remove_details_document,
    request_has_form,
)
from studies.models.models import SubtopicMaterial
from sqlalchemy import and_, func
from auth.middleware.token_middleware import token_refresh_middleware
from sqlalchemy.exc import IntegrityError
from datetime import datetime
import json
import os
import re
import shutil
import logging

logger = logging.getLogger(__name__)

# Create blueprints for each subject-related entity
seasons_bp = Blueprint('seasons', __name__)
subjects_bp = Blueprint('subjects', __name__)
topics_bp = Blueprint('topics', __name__)
subtopics_bp = Blueprint('subtopics', __name__)
season_subjects_bp = Blueprint('season_subjects', __name__)
season_applicants_bp = Blueprint('season_applicants', __name__)

# Token refresh hooks removed; no backend-managed timeouts

# Season routes
@seasons_bp.route('/seasons', methods=['GET'])
@jwt_required()
def get_seasons():
    try:
        db = get_db()
        seasons = db.query(Season).all()
        return jsonify({
            "status": "success",
            "data": [SeasonInDB.from_orm(season).dict() for season in seasons]
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@seasons_bp.route('/seasons/<int:season_id>', methods=['GET'])
@jwt_required()
def get_season(season_id):
    try:
        db = get_db()
        season = db.query(Season).filter(Season.id == season_id).first()
        if not season:
            return jsonify({
                "status": "error",
                "message": "Season not found"
            }), 404
        return jsonify({
            "status": "success",
            "data": SeasonInDB.from_orm(season).dict()
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@seasons_bp.route('/seasons', methods=['POST'])
@jwt_required()
def create_season():
    try:
        db = get_db()
        data = request.get_json()
        season_data = SeasonCreate(**data)
        season = Season(**season_data.dict())
        db.add(season)
        db.commit()
        db.refresh(season)
        return jsonify({
            "status": "success",
            "data": SeasonInDB.from_orm(season).dict()
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@seasons_bp.route('/season-pending-subjects/<int:season_id>', methods=['GET'])
@jwt_required()
def get_season_pending_subjects(season_id):
    """Get all active subjects that are not added to the specified season"""
    try:
        db = get_db()
        
        # First verify that the season exists
        season = db.query(Season)\
            .filter(
                and_(
                    Season.id == season_id,
                    Season.is_active == True
                )
            ).first()
        
        if not season:
            return jsonify({
                "status": "error",
                "message": "Season not found"
            }), 404

        # Get pagination parameters
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        
        # Subquery to get all subject IDs that are already in season_subjects
        existing_subject_ids = db.query(SeasonSubject.subject_id)\
            .filter(
                SeasonSubject.season_id == season_id,
                SeasonSubject.is_active == True
            )
        
        # Main query to get subjects that are not in the subquery
        query = db.query(Subject)\
            .filter(
                Subject.is_active == True,
                ~Subject.id.in_(existing_subject_ids)
            )
        
        # Get total count for pagination
        total_count = query.count()
        
        # Apply pagination
        subjects = query.order_by(Subject.code.asc())\
            .offset((page - 1) * per_page)\
            .limit(per_page)\
            .all()
        
        return jsonify({
            "status": "success",
            "message": "Pending subjects retrieved successfully",
            "data": {
                "subjects": [subject_to_dict(subject) for subject in subjects],
                "pagination": {
                    "total": total_count,
                    "page": page,
                    "per_page": per_page,
                    "total_pages": (total_count + per_page - 1) // per_page
                }
            }
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@seasons_bp.route('/seasons/available-seasons', methods=['GET'])
@jwt_required()
def get_available_seasons():
    """Get all seasons that have subjects the user hasn't applied for"""
    try:
        # Get current user ID from JWT token
        current_user_id = get_jwt_identity()
        db = get_db()
        
        # Get all seasons that are active and have subjects
        seasons_with_subjects = db.query(Season).join(
            SeasonSubject
        ).filter(
            and_(
                Season.is_active == True,
                SeasonSubject.is_active == True
            )
        ).distinct().all()

        # Get all seasons the user has already applied for (excluding withdrawn applications)
        applied_seasons = db.query(ApplicationDetail.season_id)\
            .join(Application, ApplicationDetail.application_id == Application.id)\
            .filter(
                and_(
                    Application.user_id == current_user_id,
                    Application.is_active == True,
                    ApplicationDetail.is_active == True,
                    Application.status != ApplicationStatus.withdrawn.value  # Exclude withdrawn applications
                )
            ).distinct().all()
        applied_season_ids = [season[0] for season in applied_seasons]

        # Filter out seasons the user has already applied for
        available_seasons = [
            season for season in seasons_with_subjects 
            if season.id not in applied_season_ids
        ]

        return jsonify({
            "status": "success",
            "data": [SeasonInDB.from_orm(season).dict() for season in available_seasons]
        }), 200
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

def _annotate_study_windows(db, user_id, applied_subjects):
    """Replace the application-date clock with the logged study window."""
    from study_access.services.access_service import StudyAccessService

    windows = StudyAccessService(db).windows_for_user(
        user_id,
        [item["id"] for item in applied_subjects],
    )
    for item in applied_subjects:
        status = item.get("application_status")
        status_value = status.value if hasattr(status, "value") else status
        window = windows.get(item["id"])
        if status_value != ApplicationStatus.approved.value or not window:
            item["access_expired"] = False
            item["days_remaining"] = None
            item["study_status"] = "unavailable"
            item["can_study"] = False
            continue
        item["access_expired"] = window["access_expired"]
        item["days_remaining"] = window["days_remaining"]
        item["study_status"] = window["status"]
        item["can_study"] = window["can_study"]
        item["study_access"] = window


@subjects_bp.route('/available-subjects', methods=['GET'])
@jwt_required()
def get_available_subjects():
    """Get subjects available to the current user.
    
    Returns subjects the student has not applied for, plus subjects they have
    already applied for. Study access is tracked separately and begins when the
    student starts studying.
    """
    try:
        from datetime import datetime
        current_user_id = get_jwt_identity()
        db = get_db()
        
        # Get all active subjects
        all_subjects = db.query(Subject)\
            .filter(
                and_(
                    Subject.is_active == True,
                    Subject.deleted_at.is_(None)
                )
            ).order_by(Subject.code.asc()).all()

        # Get all applications for this user (any status)
        # We check all applications to prevent duplicate applications
        user_applications = db.query(ApplicationDetail)\
            .join(Application, ApplicationDetail.application_id == Application.id)\
            .filter(
                and_(
                    Application.user_id == current_user_id,
                    Application.is_active == True,
                    ApplicationDetail.is_active == True,
                    Application.deleted_at.is_(None),
                    ApplicationDetail.deleted_at.is_(None)
                )
            ).all()
        
        # Create a map of subject_id -> application_detail for quick lookup
        applied_subjects_map = {
            app_detail.subject_id: app_detail 
            for app_detail in user_applications
        }
        
        # Separate subjects into available and applied
        available_subjects = []
        applied_subjects = []
        current_date = datetime.utcnow()

        for subject in all_subjects:
            subject_id = subject.id

            # Check if user has applied for this subject
            if subject_id not in applied_subjects_map:
                # User hasn't applied - available
                subject_dict = subject_to_dict(subject)
                subject_dict['availability_reason'] = "not_applied"
                available_subjects.append(subject_dict)
            else:
                # User has applied - get application details
                app_detail = applied_subjects_map[subject_id]

                # Get the application
                application = db.query(Application).filter(Application.id == app_detail.application_id).first()

                subject_dict = subject_to_dict(subject)
                subject_dict['application_id'] = application.id if application else None
                subject_dict['application_status'] = application.status if application else "unknown"
                subject_dict['application_date'] = app_detail.created_at.isoformat() if app_detail.created_at else None
                subject_dict['fee'] = app_detail.fee

                if app_detail.created_at:
                    subject_dict['days_since_application'] = (current_date - app_detail.created_at).days

                subject_dict['duration_days'] = subject.duration_days
                applied_subjects.append(subject_dict)

        _annotate_study_windows(db, int(current_user_id), applied_subjects)

        return jsonify({
            "status": "success",
            "message": "Subjects retrieved successfully",
            "data": {
                "available_subjects": available_subjects,
                "applied_subjects": applied_subjects
            }
        }), 200
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@seasons_bp.route('/seasons/<int:season_id>/user-available-subjects', methods=['GET'])
@jwt_required()
def get_user_available_subjects(season_id):
    """Get all subjects under a season that the user hasn't applied for"""
    try:
        # Get current user ID from JWT token
        current_user_id = get_jwt_identity()
        db = get_db()
        
        # First verify that the season exists and is active
        season = db.query(Season).filter(
            and_(
                Season.id == season_id,
                Season.is_active == True
            )
        ).first()
        
        if not season:
            return jsonify({
                "status": "error",
                "message": "Season not found or inactive"
            }), 404

        # Get all subjects that are active in this season
        subjects_in_season = db.query(Subject)\
            .join(SeasonSubject, Subject.id == SeasonSubject.subject_id)\
            .filter(
                and_(
                    SeasonSubject.season_id == season_id,
                    SeasonSubject.is_active == True,
                    Subject.is_active == True
                )
            ).order_by(Subject.code.asc()).distinct().all()

        # Get all subjects the user has already applied for in this season (excluding withdrawn applications)
        applied_subjects = db.query(ApplicationDetail.subject_id)\
            .join(Application, ApplicationDetail.application_id == Application.id)\
            .filter(
                and_(
                    Application.user_id == current_user_id,
                    ApplicationDetail.season_id == season_id,
                    Application.is_active == True,
                    ApplicationDetail.is_active == True,
                    Application.status != ApplicationStatus.withdrawn.value  # Exclude withdrawn applications
                )
            ).distinct().all()
        applied_subject_ids = [subject[0] for subject in applied_subjects]

        # Filter out subjects the user has already applied for
        available_subjects = [
            subject_to_dict(subject)
            for subject in subjects_in_season 
            if subject.id not in applied_subject_ids
        ]

        return jsonify({
            "status": "success",
            "data": available_subjects
        }), 200
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@seasons_bp.route('/seasons/<int:season_id>/available-subjects-list', methods=['GET'])
@jwt_required()
def get_available_subjects(season_id):
    """Get all subjects under a season that the user hasn't applied for"""
    try:
        # Get current user ID from JWT token
        current_user_id = get_jwt_identity()
        db = get_db()
        
        # First verify that the season exists and is active
        season = db.query(Season).filter(
            and_(
                Season.id == season_id,
                Season.is_active == True
            )
        ).first()
        
        if not season:
            return jsonify({
                "status": "error",
                "message": "Season not found or inactive"
            }), 404

        # Get all subjects that are active in this season
        available_subjects = db.query(
            Subject.id,
            Subject.name,
            Subject.code,
            Subject.current_price,
            Subject.is_most_popular,
            Subject.is_best_price,
            Subject.is_most_recent,
            func.count(ApplicationDetail.id).label('enrolled')
        ).join(
            SeasonSubject, Subject.id == SeasonSubject.subject_id
        ).outerjoin(
            ApplicationDetail,
            and_(
                ApplicationDetail.subject_id == Subject.id,
                ApplicationDetail.season_id == season_id,
                ApplicationDetail.is_active == True
            )
        ).filter(
            and_(
                SeasonSubject.season_id == season_id,
                SeasonSubject.is_active == True,
                Subject.is_active == True
            )
        ).group_by(
            Subject.id,
            Subject.name,
            Subject.code,
            Subject.current_price,
            Subject.is_most_popular,
            Subject.is_best_price,
            Subject.is_most_recent,
        ).order_by(Subject.code.asc()).all()

        # Get all subjects the user has already applied for in this season (excluding withdrawn applications)
        applied_subjects = db.query(ApplicationDetail.subject_id)\
            .join(Application, ApplicationDetail.application_id == Application.id)\
            .filter(
                and_(
                    Application.user_id == current_user_id,
                    ApplicationDetail.season_id == season_id,
                    Application.is_active == True,
                    ApplicationDetail.is_active == True,
                    Application.status != ApplicationStatus.withdrawn.value  # Exclude withdrawn applications
                )
            ).distinct().all()
        applied_subject_ids = [subject[0] for subject in applied_subjects]

        # Get all subjects the user has already applied for in this season (excluding withdrawn applications)
        applied_subjects = db.query(ApplicationDetail.subject_id)\
            .join(Application, ApplicationDetail.application_id == Application.id)\
            .filter(
                and_(
                    Application.user_id == current_user_id,
                    ApplicationDetail.season_id == season_id,
                    Application.is_active == True,
                    ApplicationDetail.is_active == True,
                    Application.status != ApplicationStatus.withdrawn.value
                )
            ).distinct().all()
        applied_subject_ids = [subject[0] for subject in applied_subjects]

        # Format the response
        subjects_data = []
        for subject in available_subjects:
            if subject.id not in applied_subject_ids:
                subjects_data.append({
                    "id": subject.id,
                    "subject_id": subject.id,
                    "name": subject.name,
                    "code": subject.code,
                    "price": subject.current_price,
                    "capacity": 0,  # Default to 0 since capacity is not tracked
                    "enrolled": subject.enrolled,
                    **subject_badge_fields(subject),
                })

        return jsonify({
            "status": "success",
            "data": subjects_data
        }), 200
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

# Subject routes
@subjects_bp.route('/subjects', methods=['GET'])
@jwt_required()
def get_subjects():
    try:
        db = get_db()
        
        # Get pagination parameters
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', type=int)  # No default - return all if not specified
        
        # If no per_page specified, return all subjects
        if per_page is None:
            per_page = 1000  # Large number to get all subjects
            page = 1  # Reset to first page when getting all
        
        offset = (page - 1) * per_page
        
        # Build query excluding deleted records and load topics
        query = db.query(Subject)\
            .options(joinedload(Subject.topics))\
            .filter(Subject.deleted_at.is_(None))

        # Get total count for pagination
        total_count = query.count()

        # Get paginated subjects with topics
        subjects = query.order_by(Subject.code.asc())\
            .offset(offset)\
            .limit(per_page)\
            .all()

        # Prepare response data with topics included
        subjects_data = []
        for subject in subjects:
            subject_dict = subject_to_dict(subject)
            # Add topics to the subject
            subject_dict['topics'] = [
                TopicInDB.from_orm(topic).dict()
                for topic in subject.topics
                if topic.is_active == True  # Only include active topics
            ]
            subjects_data.append(subject_dict)

        response_data = {
            "subjects": subjects_data
        }
        
        # Only include pagination info if per_page was specified
        if request.args.get('per_page') is not None:
            response_data["pagination"] = {
                "total": total_count,
                "page": page,
                "per_page": per_page,
                "total_pages": (total_count + per_page - 1) // per_page
            }
        else:
            response_data["total"] = total_count
            response_data["message"] = "All subjects returned (no pagination)"
        
        return jsonify({
            "status": "success",
            "data": response_data
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subjects_bp.route('/subjects/<int:subject_id>', methods=['GET'])
@jwt_required()
def get_subject(subject_id):
    try:
        db = get_db()
        subject = db.query(Subject)\
            .options(joinedload(Subject.topics))\
            .filter(Subject.id == subject_id)\
            .first()
        if not subject:
            return jsonify({
                "status": "error",
                "message": "Subject not found"
            }), 404

        subject_dict = subject_to_dict(subject)
        # Add topics to the subject
        subject_dict['topics'] = [
            TopicInDB.from_orm(topic).dict()
            for topic in subject.topics
            if topic.is_active == True  # Only include active topics
        ]

        return jsonify({
            "status": "success",
            "data": subject_dict
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subjects_bp.route('/subjects', methods=['POST'])
@jwt_required()
def create_subject():
    try:
        db = get_db()
        data, parse_error, status = parse_subject_create_payload()
        if parse_error:
            return jsonify({
                "status": "error",
                "message": parse_error
            }), int(status or 400)

        details_document_url = None
        doc_file = get_details_document_file()
        if doc_file and doc_file.filename:
            details_document_url, upload_error = handle_subject_details_document_upload(
                doc_file,
                data.get("code", "subject"),
            )
            if upload_error:
                return jsonify({
                    "status": "error",
                    "message": upload_error
                }), 400

        subject_data = SubjectCreate(**data)
        subject = Subject(**subject_data.dict())
        if details_document_url:
            subject.details_document_url = details_document_url
        db.add(subject)
        db.commit()
        db.refresh(subject)
        return jsonify({
            "status": "success",
            "data": subject_to_dict(subject)
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subjects_bp.route('/subjects/with-topic-subtopic', methods=['POST'])
@jwt_required()
def create_subject_with_topic_subtopic():
    """Create a new subject with associated topic and subtopic"""
    try:
        db = get_db()
        details_document_url = None

        if request_has_form():
            for field in ("subject", "topic", "subtopic"):
                if not request.form.get(field):
                    return jsonify({
                        "status": "error",
                        "message": f"{field} is required as JSON when uploading a details document"
                    }), 400
            data = {
                "subject": json.loads(request.form.get("subject")),
                "topic": json.loads(request.form.get("topic")),
                "subtopic": json.loads(request.form.get("subtopic")),
            }
            doc_file = get_details_document_file()
            if doc_file and doc_file.filename:
                details_document_url, upload_error = handle_subject_details_document_upload(
                    doc_file,
                    data["subject"].get("code", "subject"),
                )
                if upload_error:
                    return jsonify({
                        "status": "error",
                        "message": upload_error
                    }), 400
        else:
            data = request.get_json()
        
        # Validate subject data
        subject_data = SubjectCreate(**data['subject'])
        
        # Start transaction
        try:
            # Create subject
            db_subject = Subject(
                name=subject_data.name,
                code=subject_data.code,
                description=subject_data.description,
                current_price=subject_data.current_price,
                duration_days=subject_data.duration_days,
                trial_duration_days=subject_data.trial_duration_days,
                extension_price=subject_data.extension_price,
                display_rank=subject_data.display_rank,
                is_most_popular=subject_data.is_most_popular,
                is_best_price=subject_data.is_best_price,
                is_most_recent=subject_data.is_most_recent,
                is_active=subject_data.is_active,
                details_document_url=details_document_url,
                created_by=subject_data.created_by,
                updated_by=subject_data.updated_by
            )
            db.add(db_subject)
            db.flush()  # Flush to get subject ID
            
            # Create topic with subject_id
            topic_data = TopicCreate(**{
                **data['topic'],
                'subject_id': db_subject.id,  # Set the subject_id after subject creation
                'created_by': subject_data.created_by,
                'updated_by': subject_data.updated_by
            })
            db_topic = Topic(
                subject_id=topic_data.subject_id,
                name=topic_data.name,
                code=topic_data.code,
                description=topic_data.description,
                is_active=topic_data.is_active,
                created_by=topic_data.created_by,
                updated_by=topic_data.updated_by
            )
            db.add(db_topic)
            db.flush()  # Flush to get topic ID
            
            # Create subtopic with topic_id
            subtopic_data = SubTopicCreate(**{
                **data['subtopic'],
                'topic_id': db_topic.id,  # Set the topic_id after topic creation
                'created_by': subject_data.created_by,
                'updated_by': subject_data.updated_by
            })
            db_subtopic = SubTopic(
                topic_id=subtopic_data.topic_id,
                name=subtopic_data.name,
                code=subtopic_data.code,
                description=subtopic_data.description,
                is_active=subtopic_data.is_active,
                created_by=subtopic_data.created_by,
                updated_by=subtopic_data.updated_by
            )
            db.add(db_subtopic)
            
            # Commit the transaction
            db.commit()
            
            # Refresh all objects to get their complete data
            db.refresh(db_subject)
            db.refresh(db_topic)
            db.refresh(db_subtopic)
            
            return jsonify({
                "status": "success",
                "message": "Subject with topic and subtopic created successfully",
                "data": {
                    "subject": subject_to_dict(db_subject),
                    "topic": TopicInDB.from_orm(db_topic).dict(),
                    "subtopic": SubTopicInDB.from_orm(db_subtopic).dict()
                }
            }), 201
            
        except IntegrityError as e:
            db.rollback()
            error_message = str(e)
            if "subjects.code" in error_message:
                return jsonify({
                    "status": "error",
                    "message": "A subject with this code already exists"
                }), 400
            elif "topics.code" in error_message:
                return jsonify({
                    "status": "error",
                    "message": "A topic with this code already exists"
                }), 400
            elif "sub_topics.code" in error_message:
                return jsonify({
                    "status": "error",
                    "message": "A subtopic with this code already exists"
                }), 400
            else:
                return jsonify({
                    "status": "error",
                    "message": "One of the codes (subject, topic, or subtopic) already exists"
                }), 400
            
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 400
    finally:
        db.close()

@subjects_bp.route('/subjects/<int:subject_id>', methods=['PUT'])
@jwt_required()
def update_subject(subject_id):
    """Update a specific subject (including is_active for re-activation)."""
    try:
        db = get_db()
        subject = db.query(Subject).filter(Subject.id == subject_id).first()
        if not subject:
            return jsonify({
                "status": "error",
                "message": "Subject not found"
            }), 404

        data, parse_error, status = parse_subject_update_payload()
        if parse_error:
            return jsonify({
                "status": "error",
                "message": parse_error
            }), int(status or 400)

        doc_file = get_details_document_file()
        if doc_file and doc_file.filename:
            details_document_url, upload_error = handle_subject_details_document_upload(
                doc_file,
                data.get("code") or subject.code,
            )
            if upload_error:
                return jsonify({
                    "status": "error",
                    "message": upload_error
                }), 400
            delete_subject_details_document(subject.details_document_url)
            subject.details_document_url = details_document_url
        elif should_remove_details_document():
            delete_subject_details_document(subject.details_document_url)
            subject.details_document_url = None

        subject_data = SubjectUpdate(**data)
        
        update_data = subject_data.dict(exclude_unset=True)
        for field, value in update_data.items():
            setattr(subject, field, value)
        
        db.commit()
        db.refresh(subject)
        
        return jsonify({
            "status": "success",
            "message": "Subject updated successfully",
            "data": subject_to_dict(subject)
        }), 200
        
    except IntegrityError:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": "Subject code already exists"
        }), 400
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subjects_bp.route('/subjects/<int:subject_id>/details-document', methods=['POST'])
@jwt_required()
def upload_subject_details_document(subject_id):
    """Upload or replace the details document for an existing subject."""
    try:
        db = get_db()
        subject = db.query(Subject).filter(
            Subject.id == subject_id,
            Subject.deleted_at.is_(None),
        ).first()
        if not subject:
            return jsonify({
                "status": "error",
                "message": "Subject not found"
            }), 404

        doc_file = get_details_document_file()
        if not doc_file or not doc_file.filename:
            return jsonify({
                "status": "error",
                "message": "details_document file is required"
            }), 400

        details_document_url, upload_error = replace_subject_details_document(subject, doc_file)
        if upload_error:
            return jsonify({
                "status": "error",
                "message": upload_error
            }), 400

        updated_by = request.form.get("updated_by") or get_jwt_identity()
        subject.details_document_url = details_document_url
        subject.updated_by = int(updated_by)

        db.commit()
        db.refresh(subject)

        return jsonify({
            "status": "success",
            "message": "Subject details document uploaded successfully",
            "data": {
                "id": subject.id,
                "details_document_url": subject.details_document_url,
                "subject": subject_to_dict(subject),
            }
        }), 200
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()


@subjects_bp.route('/subjects/<int:subject_id>/details-document', methods=['DELETE'])
@jwt_required()
def delete_subject_details_document_endpoint(subject_id):
    """Remove the details document from an existing subject."""
    try:
        db = get_db()
        subject = db.query(Subject).filter(
            Subject.id == subject_id,
            Subject.deleted_at.is_(None),
        ).first()
        if not subject:
            return jsonify({
                "status": "error",
                "message": "Subject not found"
            }), 404

        if not subject.details_document_url:
            return jsonify({
                "status": "error",
                "message": "Subject has no details document"
            }), 404

        delete_subject_details_document(subject.details_document_url)
        subject.details_document_url = None

        payload = request.get_json(silent=True) or {}
        updated_by = (
            payload.get("updated_by")
            or request.form.get("updated_by")
            or get_jwt_identity()
        )
        subject.updated_by = int(updated_by)

        db.commit()
        db.refresh(subject)

        return jsonify({
            "status": "success",
            "message": "Subject details document removed successfully",
            "data": subject_to_dict(subject)
        }), 200
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subjects_bp.route('/subjects/<int:subject_id>', methods=['DELETE'])
@jwt_required()
def delete_subject(subject_id):
    """Delete a subject by ID"""
    try:
        db = get_db()
        subject = db.query(Subject).filter(
            Subject.id == subject_id,
            Subject.deleted_at.is_(None)
        ).first()
        
        if not subject:
            return jsonify({
                "status": "error",
                "message": "Subject not found"
            }), 404
            
        # Soft delete by setting deleted_at
        subject.deleted_at = func.current_timestamp()
        db.commit()
        
        return jsonify({
            "status": "success",
            "message": "Subject deleted successfully"
        }), 200
        
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

TOPIC_ADMIN_ROLE_CODES = {"SUPADM", "SYSADMIN", "FACILITATOR"}


def _user_can_list_all_topics(db, user_id) -> bool:
    from auth.models.models import User, UserRole, Role

    user = db.query(User).filter(User.id == user_id).first()
    if user is not None and user.is_admin:
        return True
    codes = {
        code
        for (code,) in db.query(Role.code)
        .join(UserRole, UserRole.role_id == Role.id)
        .filter(
            UserRole.user_id == user_id,
            UserRole.is_active.is_(True),
            UserRole.deleted_at.is_(None),
        )
        .all()
    }
    return bool(codes & TOPIC_ADMIN_ROLE_CODES)


def _list_topics(active_only: bool):
    db = get_db()
    try:
        subject_id = request.args.get('subject_id', type=int)
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        offset = (page - 1) * per_page

        query = db.query(Topic)
        if subject_id:
            query = query.filter(Topic.subject_id == subject_id)
        if active_only:
            query = query.filter(Topic.is_active.is_(True))

        total_count = query.count()
        topics = query.order_by(Topic.code.asc()).offset(offset).limit(per_page).all()
        return jsonify({
            "status": "success",
            "data": {
                "topics": [TopicInDB.from_orm(topic).dict() for topic in topics],
                "pagination": {
                    "total": total_count,
                    "page": page,
                    "per_page": per_page,
                    "total_pages": (total_count + per_page - 1) // per_page
                }
            }
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()


# Topic routes
@topics_bp.route('/topics', methods=['GET'])
@jwt_required()
def get_topics():
    """Learner list. Inactive topics are omitted."""
    return _list_topics(active_only=True)


@topics_bp.route('/admin/topics', methods=['GET'])
@jwt_required()
def get_admin_topics():
    """Admin list. Includes inactive topics."""
    db = get_db()
    try:
        if not _user_can_list_all_topics(db, get_jwt_identity()):
            return jsonify({
                "status": "error",
                "message": "Admin privileges required"
            }), 403
    finally:
        db.close()
    return _list_topics(active_only=False)

@topics_bp.route('/topics/<int:topic_id>', methods=['GET'])
@jwt_required()
def get_topic(topic_id):
    try:
        db = get_db()
        topic = db.query(Topic).filter(Topic.id == topic_id).first()
        if not topic:
            return jsonify({
                "status": "error",
                "message": "Topic not found"
            }), 404
        return jsonify({
            "status": "success",
            "data": TopicInDB.from_orm(topic).dict()
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@topics_bp.route('/topics/<int:topic_id>', methods=['PUT'])
@jwt_required()
def update_topic(topic_id):
    """Update a specific topic (including is_active status)."""
    try:
        db = get_db()
        topic = db.query(Topic).filter(Topic.id == topic_id).first()
        if not topic:
            return jsonify({
                "status": "error",
                "message": "Topic not found"
            }), 404
        data = request.get_json()
        topic_data = TopicUpdate(**data)
        
        update_data = topic_data.dict(exclude_unset=True)
        for field, value in update_data.items():
            setattr(topic, field, value)
        
        db.commit()
        db.refresh(topic)
        
        return jsonify({
            "status": "success",
            "message": "Topic updated successfully",
            "data": TopicInDB.from_orm(topic).dict()
        }), 200
        
    except IntegrityError:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": "A topic with this code already exists"
        }), 400
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@topics_bp.route('/topics/<int:topic_id>', methods=['DELETE'])
@jwt_required()
def delete_topic(topic_id):
    """Hard delete a topic (and cascade to subtopics via FK)."""
    try:
        db = get_db()
        topic = db.query(Topic).filter(Topic.id == topic_id).first()
        if not topic:
            return jsonify({
                "status": "error",
                "message": "Topic not found"
            }), 404
        db.delete(topic)
        db.commit()
        return jsonify({
            "status": "success",
            "message": "Topic deleted successfully"
        }), 200
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@topics_bp.route('/topics', methods=['POST'])
@jwt_required()
def create_topic():
    """Create a new topic with optional associated subtopic"""
    try:
        db = get_db()
        data = request.get_json()
        
        # Check if this is nested format (topic + subtopic) or flat format (topic only)
        if 'topic' in data and 'subtopic' in data:
            # Nested format - create topic with subtopic
            topic_data = TopicCreate(**data['topic'])
            
            # Verify that the subject exists
            subject = db.query(Subject).filter(
                Subject.id == topic_data.subject_id,
                Subject.deleted_at.is_(None)
            ).first()
            
            if not subject:
                return jsonify({
                    "status": "error",
                    "message": "Subject not found"
                }), 404
            
            # Create topic
            db_topic = Topic(
                subject_id=topic_data.subject_id,
                name=topic_data.name,
                code=topic_data.code,
                description=topic_data.description,
                is_active=topic_data.is_active,
                created_by=topic_data.created_by,
                updated_by=topic_data.updated_by
            )
            db.add(db_topic)
            db.flush()  # Flush to get topic ID
            
            # Create subtopic with topic_id
            subtopic_data = SubTopicCreate(**{
                **data['subtopic'],
                'topic_id': db_topic.id,  # Set the topic_id after topic creation
                'created_by': topic_data.created_by,
                'updated_by': topic_data.updated_by
            })
            db_subtopic = SubTopic(
                topic_id=subtopic_data.topic_id,
                name=subtopic_data.name,
                code=subtopic_data.code,
                description=subtopic_data.description,
                is_active=subtopic_data.is_active,
                created_by=subtopic_data.created_by,
                updated_by=subtopic_data.updated_by
            )
            db.add(db_subtopic)
            
            # Commit the transaction
            db.commit()
            
            # Refresh all objects to get their complete data
            db.refresh(db_topic)
            db.refresh(db_subtopic)
            
            return jsonify({
                "status": "success",
                "message": "Topic with subtopic created successfully",
                "data": {
                    "topic": TopicInDB.from_orm(db_topic).dict(),
                    "subtopic": SubTopicInDB.from_orm(db_subtopic).dict()
                }
            }), 201
        else:
            # Flat format - create topic only
            topic_data = TopicCreate(**data)
            topic = Topic(**topic_data.dict())
            db.add(topic)
            db.commit()
            db.refresh(topic)
            return jsonify({
                "status": "success",
                "data": TopicInDB.from_orm(topic).dict()
            }), 201
            
    except IntegrityError as e:
        db.rollback()
        error_message = str(e)
        if "topics.code" in error_message or "Duplicate entry" in error_message:
            return jsonify({
                "status": "error",
                "message": "A topic with this code already exists"
            }), 400
        elif "sub_topics.code" in error_message:
            return jsonify({
                "status": "error",
                "message": "A subtopic with this code already exists"
            }), 400
        else:
            return jsonify({
                "status": "error",
                "message": "Database integrity error"
            }), 400
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

# SubTopic routes
@subtopics_bp.route('/subtopics', methods=['GET'])
@jwt_required()
def get_subtopics():
    try:
        db = get_db()
        
        # Get query parameters
        topic_id = request.args.get('topic_id', type=int)
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        
        # Calculate offset
        offset = (page - 1) * per_page
        
        # Build query
        query = db.query(SubTopic)
        
        # Apply topic filter if provided
        if topic_id:
            query = query.filter(SubTopic.topic_id == topic_id)
        
        # Get total count
        total_count = query.count()
        
        # Get paginated subtopics
        subtopics = query.order_by(SubTopic.code.asc())\
            .offset(offset)\
            .limit(per_page)\
            .all()
        
        return jsonify({
            "status": "success",
            "data": {
                "subtopics": [SubTopicInDB.from_orm(subtopic).dict() for subtopic in subtopics],
                "pagination": {
                    "total": total_count,
                    "page": page,
                    "per_page": per_page,
                    "total_pages": (total_count + per_page - 1) // per_page
                }
            }
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subtopics_bp.route('/subtopics/<int:subtopic_id>', methods=['GET'])
@jwt_required()
def get_subtopic(subtopic_id):
    try:
        db = get_db()
        subtopic = db.query(SubTopic).filter(SubTopic.id == subtopic_id).first()
        if not subtopic:
            return jsonify({
                "status": "error",
                "message": "SubTopic not found"
            }), 404
        return jsonify({
            "status": "success",
            "data": SubTopicInDB.from_orm(subtopic).dict()
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subtopics_bp.route('/subtopics/<int:subtopic_id>', methods=['PUT'])
@jwt_required()
def update_subtopic(subtopic_id):
    """Update a specific subtopic (including is_active status)."""
    try:
        db = get_db()
        subtopic = db.query(SubTopic).filter(
            SubTopic.id == subtopic_id
        ).first()
        
        if not subtopic:
            return jsonify({
                "status": "error",
                "message": "SubTopic not found"
            }), 404
        
        data = request.get_json()
        subtopic_data = SubTopicUpdate(**data)
        
        update_data = subtopic_data.dict(exclude_unset=True)
        for field, value in update_data.items():
            setattr(subtopic, field, value)
        
        db.commit()
        db.refresh(subtopic)
        
        return jsonify({
            "status": "success",
            "message": "SubTopic updated successfully",
            "data": SubTopicInDB.from_orm(subtopic).dict()
        }), 200
        
    except IntegrityError:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": "A subtopic with this code already exists"
        }), 400
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subtopics_bp.route('/subtopics/<int:subtopic_id>', methods=['DELETE'])
@jwt_required()
def delete_subtopic(subtopic_id):
    """Permanently delete a subtopic and all related materials"""
    try:
        db = get_db()
        subtopic = db.query(SubTopic).filter(
            SubTopic.id == subtopic_id
        ).first()
        
        if not subtopic:
            return jsonify({
                "status": "error",
                "message": "SubTopic not found"
            }), 404
        
        # Get all materials for this subtopic
        materials = db.query(SubtopicMaterial).filter(
            SubtopicMaterial.subtopic_id == subtopic_id
        ).all()
        
        # Import here to avoid circular imports
        from config import UPLOAD_FOLDER
        
        # Clean up each material's external resources before deletion
        for material in materials:
            try:
                # Delete VdoCipher video if this is a DRM-protected video
                if material.vdocipher_video_id and material.requires_drm:
                    try:
                        from services.vdocipher_service import VdoCipherService
                        vdocipher = VdoCipherService()
                        vdocipher.delete_video(material.vdocipher_video_id)
                        logger.info(f"✅ Deleted VdoCipher video {material.vdocipher_video_id} for material {material.id}")
                    except Exception as vdo_err:
                        logger.warning(f"Failed to delete VdoCipher video {material.vdocipher_video_id}: {vdo_err}")
                        # Continue with cleanup even if VdoCipher deletion fails
                
                # Clean up filesystem files
                try:
                    path_value = (material.material_path or '').replace('\\', '/')
                    storage_location = getattr(material, 'storage_location', 'local')
                    
                    # Helper: safely remove a file or directory tree if it exists
                    def safe_remove(path_to_remove):
                        try:
                            if os.path.isdir(path_to_remove):
                                shutil.rmtree(path_to_remove, ignore_errors=True)
                            elif os.path.isfile(path_to_remove):
                                os.remove(path_to_remove)
                        except Exception as _fs_err:
                            logger.warning(f"Failed to remove path {path_to_remove}: {_fs_err}")
                    
                    # If this material produced local HLS, remove its folder
                    if storage_location == 'local' and path_value.endswith('output.m3u8'):
                        try:
                            manifest_abs = path_value
                            if not manifest_abs.startswith('storage/'):
                                manifest_abs = os.path.join(UPLOAD_FOLDER, path_value)
                            # Parent directory that contains manifest and segments
                            hls_dir = os.path.dirname(manifest_abs)
                            # Extra safety: ensure we're inside uploads/hls
                            if os.path.abspath(hls_dir).startswith(os.path.abspath(os.path.join(UPLOAD_FOLDER, 'hls'))):
                                safe_remove(hls_dir)
                        except Exception as _hls_err:
                            logger.warning(f"Error removing HLS folder for material {material.id}: {_hls_err}")
                    
                    # If a temp upload directory exists for this material, remove it as well
                    try:
                        m = re.search(r"temp/([a-f0-9\-]{36})/", path_value, re.IGNORECASE)
                        if m:
                            uuid_part = m.group(1)
                            temp_dir = os.path.join(UPLOAD_FOLDER, 'temp', uuid_part)
                            if os.path.abspath(temp_dir).startswith(os.path.abspath(os.path.join(UPLOAD_FOLDER, 'temp'))):
                                safe_remove(temp_dir)
                    except Exception as _tmp_err:
                        logger.warning(f"Error removing temp folder for material {material.id}: {_tmp_err}")
                except Exception as _cleanup_err:
                    logger.warning(f"Cleanup error for material {material.id}: {_cleanup_err}")
                    
            except Exception as material_cleanup_err:
                logger.warning(f"Error cleaning up material {material.id}: {material_cleanup_err}")
                # Continue with other materials even if one fails
        
        # Permanently delete the subtopic (cascade will delete materials at DB level)
        db.delete(subtopic)
        db.commit()
        
        logger.info(f"✅ Permanently deleted subtopic {subtopic_id} and {len(materials)} related materials")
        
        return jsonify({
            "status": "success",
            "message": f"SubTopic and {len(materials)} related materials deleted successfully"
        }), 200
        
    except Exception as e:
        db.rollback()
        logger.error(f"Error deleting subtopic {subtopic_id}: {str(e)}", exc_info=True)
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@subtopics_bp.route('/subtopics', methods=['POST'])
@jwt_required()
def create_subtopic():
    try:
        db = get_db()
        data = request.get_json()
        subtopic_data = SubTopicCreate(**data)
        subtopic = SubTopic(**subtopic_data.dict())
        db.add(subtopic)
        db.commit()
        db.refresh(subtopic)
        return jsonify({
            "status": "success",
            "data": SubTopicInDB.from_orm(subtopic).dict()
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

# SeasonSubject routes
@season_subjects_bp.route('/season-subjects', methods=['GET'])
@jwt_required()
def get_season_subjects():
    try:
        db = get_db()
        
        # Get pagination parameters
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        
        # Calculate offset
        offset = (page - 1) * per_page
        
        # Build query
        query = db.query(SeasonSubject).filter(SeasonSubject.is_active == True)
        
        # Get total count
        total_count = query.count()
        
        # Get paginated season subjects
        season_subjects = query.order_by(SeasonSubject.created_at.desc())\
            .offset(offset)\
            .limit(per_page)\
            .all()
        
        return jsonify({
            "status": "success",
            "data": {
                "season_subjects": [SeasonSubjectInDB.from_orm(ss).dict() for ss in season_subjects],
                "pagination": {
                    "total": total_count,
                    "page": page,
                    "per_page": per_page,
                    "total_pages": (total_count + per_page - 1) // per_page
                }
            }
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@season_subjects_bp.route('/season-subjects/<int:season_subject_id>', methods=['GET'])
@jwt_required()
def get_season_subject(season_subject_id):
    try:
        db = get_db()
        season_subject = db.query(SeasonSubject).filter(SeasonSubject.id == season_subject_id).first()
        if not season_subject:
            return jsonify({
                "status": "error",
                "message": "SeasonSubject not found"
            }), 404
        return jsonify({
            "status": "success",
            "data": SeasonSubjectInDB.from_orm(season_subject).dict()
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@season_subjects_bp.route('/season-subjects', methods=['POST'])
@jwt_required()
def create_season_subject():
    try:
        db = get_db()
        data = request.get_json()
        season_subject_data = SeasonSubjectCreate(**data)
        season_subject = SeasonSubject(**season_subject_data.dict())
        db.add(season_subject)
        db.commit()
        db.refresh(season_subject)
        return jsonify({
            "status": "success",
            "data": SeasonSubjectInDB.from_orm(season_subject).dict()
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@season_subjects_bp.route('/season-subjects/season/<int:season_id>', methods=['GET'])
@jwt_required()
def get_season_subjects_by_season(season_id):
    try:
        db = get_db()
        
        # Get pagination parameters
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        
        # Calculate offset
        offset = (page - 1) * per_page
        
        # Build query
        query = db.query(SeasonSubject).filter(
            and_(
                SeasonSubject.season_id == season_id,
                SeasonSubject.is_active == True
            )
        )
        
        # Get total count
        total_count = query.count()
        
        # Get paginated season subjects
        season_subjects = query.order_by(SeasonSubject.created_at)\
            .offset(offset)\
            .limit(per_page)\
            .all()
        
        return jsonify({
            "status": "success",
            "data": {
                "season_subjects": [SeasonSubjectInDB.from_orm(ss).dict() for ss in season_subjects],
                "pagination": {
                    "total": total_count,
                    "page": page,
                    "per_page": per_page,
                    "total_pages": (total_count + per_page - 1) // per_page
                }
            }
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@season_subjects_bp.route('/season-subjects/<int:season_subject_id>/delete', methods=['DELETE'])
@jwt_required()
def delete_season_subject(season_subject_id):
    """Soft delete a season subject"""
    try:
        db = get_db()
        
        # Find the season subject
        season_subject = db.query(SeasonSubject)\
            .filter(
                and_(
                    SeasonSubject.id == season_subject_id,
                    SeasonSubject.is_active == True
                )
            ).first()
        
        if not season_subject:
            return jsonify({
                "status": "error",
                "message": "Season subject not found"
            }), 404
        
        # Soft delete by setting is_active to False
        season_subject.is_active = False
        db.commit()
        
        return jsonify({
            "status": "success",
            "message": "Season subject deleted successfully"
        })
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

# SeasonApplicant routes
@season_applicants_bp.route('/season-applicants', methods=['GET'])
@jwt_required()
def get_all_season_applicants():
    try:
        db = get_db()
        season_applicants = db.query(SeasonApplicant).all()
        return jsonify({
            "status": "success",
            "data": [SeasonApplicantInDB.from_orm(sa).dict() for sa in season_applicants]
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@season_applicants_bp.route('/season-applicants/<int:season_applicant_id>', methods=['GET'])
@jwt_required()
def get_season_applicant(season_applicant_id):
    try:
        db = get_db()
        season_applicant = db.query(SeasonApplicant).filter(SeasonApplicant.id == season_applicant_id).first()
        if not season_applicant:
            return jsonify({
                "status": "error",
                "message": "SeasonApplicant not found"
            }), 404
        return jsonify({
            "status": "success",
            "data": SeasonApplicantInDB.from_orm(season_applicant).dict()
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@season_applicants_bp.route('/season-applicants', methods=['POST'])
@jwt_required()
def create_season_applicant():
    try:
        db = get_db()
        data = request.get_json()
        season_applicant_data = SeasonApplicantCreate(**data)
        season_applicant = SeasonApplicant(**season_applicant_data.dict())
        db.add(season_applicant)
        db.commit()
        db.refresh(season_applicant)
        return jsonify({
            "status": "success",
            "data": SeasonApplicantInDB.from_orm(season_applicant).dict()
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@season_applicants_bp.route('/season-applicants/season/<int:season_id>', methods=['GET'])
@jwt_required()
def get_season_applicants(season_id):
    """Get all applicants for a specific season with pagination"""
    try:
        db = get_db()
        
        # Get season information
        season = db.query(Season).filter(Season.id == season_id).first()
        if not season:
            return jsonify({
                "status": "error",
                "message": "Season not found"
            }), 404

        # Get pagination parameters
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        offset = (page - 1) * per_page

        # Get applications for the season with user details
        query = db.query(Application, ApplicationDetail, User, Subject)\
            .join(ApplicationDetail, Application.id == ApplicationDetail.application_id)\
            .join(User, Application.user_id == User.id)\
            .join(Subject, ApplicationDetail.subject_id == Subject.id)\
            .filter(ApplicationDetail.season_id == season_id)\
            .filter(Application.is_active == True)\
            .filter(ApplicationDetail.is_active == True)

        # Count total records
        total = query.count()

        # Get paginated results
        results = query.order_by(Application.created_at.desc())\
            .offset(offset)\
            .limit(per_page)\
            .all()

        # Get all subjects for the season through season_subjects
        season_subjects = db.query(SeasonSubject, Subject)\
            .join(Subject, SeasonSubject.subject_id == Subject.id)\
            .filter(SeasonSubject.season_id == season_id)\
            .filter(SeasonSubject.is_active == True)\
            .filter(Subject.is_active == True)\
            .order_by(Subject.code.asc())\
            .all()

        # Prepare response data
        applications_data = []
        for app, detail, user, subject in results:
            applications_data.append({
                "id": app.id,
                "user": {
                    "id": user.id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "email": user.email,
                    "phone": user.phone
                },
                "application_detail": {
                    "id": detail.id,
                    "subject": {
                        "id": subject.id,
                        "name": subject.name,
                        "code": subject.code
                    },
                    "fee": detail.fee,
                    "status": detail.status.value
                },
                "application": {
                    "status": app.status.value,
                    "payment_status": app.payment_status.value,
                    "total_fee": app.total_fee,
                    "created_at": app.created_at.strftime("%a, %d %b %Y %H:%M:%S GMT"),
                    "updated_at": app.updated_at.strftime("%a, %d %b %Y %H:%M:%S GMT")
                }
            })

        subjects_data = [
            {
                "id": ss.id,
                "subject": {
                    "id": s.id,
                    "name": s.name,
                    "code": s.code
                },
                "created_at": ss.created_at.strftime("%a, %d %b %Y %H:%M:%S GMT"),
                "updated_at": ss.updated_at.strftime("%a, %d %b %Y %H:%M:%S GMT")
            }
            for ss, s in season_subjects
        ]

        return jsonify({
            "status": "success",
            "data": {
                "season": {
                    "id": season.id,
                    "name": season.name,
                    "code": season.code,
                    "start_date": season.start_date.strftime("%Y-%m-%d"),
                    "end_date": season.end_date.strftime("%Y-%m-%d"),
                    "description": season.description,
                    "is_active": season.is_active
                },
                "applications": applications_data,
                "subjects": subjects_data,
                "pagination": {
                    "total": total,
                    "page": page,
                    "per_page": per_page,
                    "total_pages": (total + per_page - 1) // per_page
                }
            }
        })

    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@season_applicants_bp.route('/user-applications/<int:user_id>', methods=['GET'])
@jwt_required()
def get_user_applications(user_id):
    """Get all applications for a specific user across all seasons"""
    try:
        db = get_db()
        
        # Get user information
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return jsonify({
                "status": "error",
                "message": "User not found"
            }), 404

        # Get pagination parameters
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        offset = (page - 1) * per_page

        # Get applications for the user with all related details
        query = db.query(Application, ApplicationDetail, Season, Subject)\
            .join(ApplicationDetail, Application.id == ApplicationDetail.application_id)\
            .join(Season, ApplicationDetail.season_id == Season.id)\
            .join(Subject, ApplicationDetail.subject_id == Subject.id)\
            .filter(Application.user_id == user_id)\
            .filter(Application.is_active == True)\
            .filter(ApplicationDetail.is_active == True)

        # Count total records
        total = query.count()

        # Get paginated results
        results = query.order_by(Application.created_at.desc())\
            .offset(offset)\
            .limit(per_page)\
            .all()

        # Prepare response data
        applications_data = []
        for app, detail, season, subject in results:
            applications_data.append({
                "id": app.id,
                "season": {
                    "id": season.id,
                    "name": season.name,
                    "code": season.code,
                    "start_date": season.start_date.strftime("%Y-%m-%d"),
                    "end_date": season.end_date.strftime("%Y-%m-%d"),
                    "description": season.description,
                    "is_active": season.is_active
                },
                "application_detail": {
                    "id": detail.id,
                    "subject": {
                        "id": subject.id,
                        "name": subject.name,
                        "code": subject.code
                    },
                    "fee": detail.fee,
                    "status": detail.status.value
                },
                "application": {
                    "status": app.status.value,
                    "payment_status": app.payment_status.value,
                    "total_fee": app.total_fee,
                    "created_at": app.created_at.strftime("%a, %d %b %Y %H:%M:%S GMT"),
                    "updated_at": app.updated_at.strftime("%a, %d %b %Y %H:%M:%S GMT")
                }
            })

        return jsonify({
            "status": "success",
            "data": {
                "user": {
                    "id": user.id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "email": user.email,
                    "phone": user.phone
                },
                "applications": applications_data,
                "pagination": {
                    "total": total,
                    "page": page,
                    "per_page": per_page,
                    "total_pages": (total + per_page - 1) // per_page
                }
            }
        })

    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()

@seasons_bp.route('/schedules/public', methods=['GET'])
def get_schedules_public():
    """Public endpoint - Get all active seasons with their subjects (no authentication required)"""
    try:
        db = get_db()
        from datetime import date
        
        # Get active seasons (current and future)
        today = date.today()
        seasons = db.query(Season).filter(
            Season.is_active == True,
            Season.end_date >= today  # Include current and future seasons
        ).order_by(Season.start_date.asc()).all()
        
        # Build response with subjects for each season
        seasons_data = []
        for season in seasons:
            # Get active subjects for this season through season_subjects
            season_subjects = db.query(SeasonSubject).filter(
                SeasonSubject.season_id == season.id,
                SeasonSubject.is_active == True
            ).all()

            subject_ids = [ss.subject_id for ss in season_subjects]
            subjects_data = []
            if subject_ids:
                subjects = db.query(Subject).filter(
                    Subject.id.in_(subject_ids),
                    Subject.deleted_at.is_(None),
                    Subject.is_active == True,
                ).order_by(Subject.code.asc()).all()

                for subject in subjects:
                    cs = db.query(CourseSubject).filter(
                        CourseSubject.subject_id == subject.id,
                        CourseSubject.is_active == True,
                    ).first()
                    course = db.query(Course).filter(Course.id == cs.course_id).first() if cs else None
                    subjects_data.append({
                        "id": subject.id,
                        "name": subject.name,
                        "code": subject.code,
                        "description": subject.description,
                        "current_price": subject.current_price,
                        "details_document_url": subject.details_document_url,
                        "course": {"id": course.id, "code": course.code, "name": course.name} if course else None,
                        **subject_badge_fields(subject),
                    })
            
            season_dict = {
                "id": season.id,
                "name": season.name,
                "code": season.code,
                "start_date": season.start_date.isoformat() if season.start_date else None,
                "end_date": season.end_date.isoformat() if season.end_date else None,
                "description": season.description,
                "is_active": season.is_active,
                "subjects": subjects_data
            }
            seasons_data.append(season_dict)
        
        return jsonify({
            "status": "success",
            "data": seasons_data
        })
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
    finally:
        db.close()
