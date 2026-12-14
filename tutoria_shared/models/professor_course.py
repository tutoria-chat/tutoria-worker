from sqlalchemy import Column, Integer, ForeignKey, Table
from .base import Base

# Association table for many-to-many relationship between professors and courses
# Note: ProfessorId references Users.UserId (not Professors.Id) since we use unified Users table
# Only the two key columns exist (TutoriaApi InitialPostgreSQL); there is no CreatedAt.
professor_courses = Table(
    "ProfessorCourses",
    Base.metadata,
    Column("ProfessorId", Integer, ForeignKey("Users.UserId"), primary_key=True),
    Column("CourseId", Integer, ForeignKey("Courses.Id"), primary_key=True),
)
