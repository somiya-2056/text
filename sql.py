import sqlite3
connection = sqlite3.connect('student.db')
cursor = connection.cursor()
table_info="""
CREATE TABLE IF NOT EXISTS student (NAME VARCHAR(20),CLASS VARCHAR(10), SECTION VARCHAR(10),MARKS INT);
"""
cursor.execute(table_info)
cursor.execute("INSERT INTO student VALUES ('Somiya','Data science', 'A', 85)")
cursor.execute("INSERT INTO student VALUES ('Shreya','Data science', 'B', 100)")
cursor.execute("INSERT INTO student VALUES ('Shailja','Data science', 'A', 86)")
cursor.execute("INSERT INTO student VALUES ('Garvik','DEVOPS', 'A', 50)")
cursor.execute("INSERT INTO student VALUES ('Swara','DEVOPS', 'A', 35)")

print("The inserted data are:")
data=cursor.execute("SELECT * FROM student")
for row in data:
    print(row)

connection.commit()
connection.close()