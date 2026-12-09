"""Creates eval.db: a small 3-table database (student, course, enrollment) used by evaluate.py.
Your real student.db is not touched. Run:  python seed_eval_db.py
"""
import os
import sqlite3

DB = "eval.db"
if os.path.exists(DB):
    os.remove(DB)

conn = sqlite3.connect(DB)
conn.executescript("""
PRAGMA foreign_keys = ON;

CREATE TABLE student (
    STUDENT_ID INTEGER PRIMARY KEY,
    NAME TEXT NOT NULL,
    CLASS TEXT,
    SECTION TEXT,
    MARKS INTEGER
);
CREATE TABLE course (
    COURSE_ID INTEGER PRIMARY KEY,
    COURSE_NAME TEXT NOT NULL,
    FACULTY TEXT,
    CREDITS INTEGER
);
CREATE TABLE enrollment (
    ENROLL_ID INTEGER PRIMARY KEY,
    STUDENT_ID INTEGER NOT NULL REFERENCES student(STUDENT_ID),
    COURSE_ID INTEGER NOT NULL REFERENCES course(COURSE_ID),
    GRADE TEXT
);

INSERT INTO student VALUES
 (1,'Somiya','Data science','A',85),
 (2,'Shreya','Data science','B',100),
 (3,'Shailja','Data science','A',86),
 (4,'Garvik','DEVOPS','A',50),
 (5,'Swara','DEVOPS','A',35),
 (6,'Riya','DEVOPS','B',90),
 (7,'Aman','Data science','B',72),
 (8,'Kabir','Cyber security','A',64),
 (9,'Meera','Cyber security','B',78),
 (10,'Neha','Data science','A',91),
 (11,'Rohan','DEVOPS','B',58),
 (12,'Tara','Cyber security','A',83);

INSERT INTO course VALUES
 (1,'Machine Learning','Dr. Rao',4),
 (2,'Cloud Computing','Dr. Iyer',3),
 (3,'Database Systems','Dr. Menon',4),
 (4,'Network Security','Dr. Khan',3),
 (5,'Statistics','Dr. Rao',3),
 (6,'Robotics','Dr. Das',2);

INSERT INTO enrollment (STUDENT_ID, COURSE_ID, GRADE) VALUES
 (1,1,'A'),(1,3,'B'),(2,1,'A'),(2,5,'A'),(3,1,'B'),(3,3,'A'),
 (4,2,'C'),(4,3,'B'),(5,2,'D'),(6,2,'A'),(6,3,'B'),(7,1,'C'),
 (7,5,'B'),(8,4,'B'),(9,4,'A'),(9,3,'B'),(10,1,'A'),(10,5,'A'),
 (11,2,'B'),(12,4,'A');
""")
conn.commit()
conn.close()
print("Created eval.db with tables: student, course, enrollment")
