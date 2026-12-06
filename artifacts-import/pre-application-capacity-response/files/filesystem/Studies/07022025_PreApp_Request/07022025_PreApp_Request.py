from openpyxl import Workbook

# Create a new Excel workbook
wb = Workbook()

# Save the workbook with the default filename
wb.save('/filesystem/Studies/Active_Queue_Report.xlsx')

# Optionally, you can add a sheet or modify the workbook as needed

# Save the workbook with the new filename
wb.save('/filesystem/Studies/Active_Queue_Report.xlsx')
